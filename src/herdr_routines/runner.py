"""Orchestrates one job run: creates the pane, starts the agent, sends the prompt, verifies the
result, and writes the terminal history record. See docs/plan-v1.md §6 for the report-file
contract and the post-run verification rationale.
"""

import logging
import subprocess
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Final, Literal, NotRequired, TypedDict

from herdr_routines.config import (
    DEFAULT_TRUSTED_REVIEW_AUTHORS,
    OPENCODE_KIND,
    Job,
)
from herdr_routines.github import GhClient, RealGhClient, TrustedAuthors
from herdr_routines.herdr import (
    AGENT_STATUS_BLOCKED,
    AGENT_STATUS_UNKNOWN,
    SETTLED_AGENT_STATUSES,
    AgentStatus,
    HerdrClient,
    HerdrCliError,
    PromptWatchdogKilled,
    build_agent_start_args,
    opencode_session_create_args,
)
from herdr_routines.repos import CheckoutBusy, ensure_repo
from herdr_routines.review_post import (
    PENDING_REVIEW_LABEL,
    ReviewPublishError,
    publish_review,
)
from herdr_routines.signing import ResignError, resign_unsigned_branch
from herdr_routines.verify import (
    VerifyContext,
    VerifyResult,
    VerifyTarget,
    run_verify_gates,
)
from herdr_routines.wait_loop import (
    PROMPT_RETRY_DELAYS_S,
    WATCHDOG_POLL_INTERVAL_S,
    drain_opencode_background,
    prompt_with_watchdog,
    settled_screen_marker,
)
from herdr_routines.wait_loop import (
    error_body_code as _error_body_code,
)
from herdr_routines.wait_loop import (
    is_retryable_prompt_error as _is_retryable_prompt_error,
)
from herdr_routines.wait_loop import (
    is_settle_timeout as _is_settle_timeout,
)
from herdr_routines.wait_loop import (
    matched_failure_marker as _matched_failure_marker,
)

__all__ = [
    "PROMPT_RETRY_DELAYS_S",
    "WATCHDOG_POLL_INTERVAL_S",
    "_error_body_code",
    "_is_retryable_prompt_error",
    "_is_settle_timeout",
]

log = logging.getLogger(__name__)

# Settle states that count as success for a scheduled (never-focused) run. Both are included
# because "idle" is what was empirically observed on herdr 0.8.2 for a never-focused pane, and
# "done" is kept in case SKILL.md's seen/unseen distinction applies under some other condition
# not exercised by the step-5 probe. See docs/plan-v1.md.
SUCCESS_AGENT_STATUSES: Final[frozenset[AgentStatus]] = SETTLED_AGENT_STATUSES

# How often _wait_for_agent_ready re-checks `agent get` while waiting for the agent's TUI to
# accept typed input. Module-level so tests can zero it out.
READY_POLL_INTERVAL_S = 1.0

# Retries for the prompt send itself, and how often the mid-run watchdog polls the visible
# screen, now live in `wait_loop` (issue 056 §4 — one copy, shared with `pipeline_run`).
# They are re-exported here under their original names because they are module-level test
# seams for the routine-job path, which is what every existing test monkeypatches.

# Screen markers scanned once after a failed prompt wait (docs/failure-reaping.md §3.2), and
# once after a settled opencode run that wrote no report (issue 091), besides the in-flight
# watchdog's two-poll scan. The first observed wedge cause: OpenCode's free-tier limit renders a "Free usage exceeded" modal
# and retries forever instead of settling. A job's `failure_markers` config overrides this
# tuple wholesale (config.py); markers appearing verbatim in the job's own prompt are skipped —
# the visible screen contains the prompt echo, so scanning would self-match.
DEFAULT_FAILURE_MARKERS: tuple[str, ...] = (
    "Free usage exceeded",  # opencode 1 and the stub upstream behind issue 091's fixtures
    "Free usage limit reached",  # Zen's real 429 on opencode 2 (captured 2026-11-26, issue 096)
    "Free limit reached",  # opencode 2 TUI's free-limit modal (real tail on the Pi 2026-11-27, issue 097)
    "You've used today's free messages",  # Zen's daily-cap notice (real tails on the Pi 2026-11-29/30, issue 100)
)


def effective_failure_markers(configured: tuple[str, ...] | None) -> tuple[str, ...]:
    """Resolve a job's markers: None means the defaults, () means scan nothing.

    One definition for every dispatch path (issue 096) — `or` here would silently turn the
    documented empty-list opt-out back on.
    """
    return DEFAULT_FAILURE_MARKERS if configured is None else configured


# Bound for the one-shot no_report nudge (issue 032): a settled idle/done agent that wrote no
# (or an empty) $ROUTINE_REPORT is nudged once, on the same still-open agent, to write it. This
# is a small top-up prompt, not another full run — job.timeout_ms is already spent by the time
# this fires — so it gets its own short, fixed budget. Module-level so tests can adjust it.
NUDGE_TIMEOUT_MS = 120_000


class TmpDiagnosis(TypedDict):
    """The /tmp diagnosis shape `diagnose_tmp` fills and the tail file formats."""

    tmp_full: bool
    df_tmp: NotRequired[str]
    du_tmp: NotRequired[str]


def diagnose_tmp() -> TmpDiagnosis:
    """Best-effort /tmp disk diagnosis for agent start failures (issue 027).
    Returns dict with df_tmp, du_tmp, tmp_full keys. Never raises — the df call is
    bounded by a 5s timeout and the size tally is a bounded filesystem walk."""
    diagnosis: TmpDiagnosis = {"tmp_full": False}
    try:
        proc = subprocess.run(
            ["df", "-h", "/tmp"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        diagnosis["df_tmp"] = proc.stdout.strip()
        # Parse Use% from df output (second line, 4th column is Use%)
        for line in proc.stdout.strip().splitlines()[1:]:
            parts = line.split()
            if len(parts) >= 5:
                pct_str = parts[4].rstrip("%")
                try:
                    if int(pct_str) >= 95:
                        diagnosis["tmp_full"] = True
                except ValueError:
                    pass
    except OSError, subprocess.TimeoutExpired:
        diagnosis["df_tmp"] = "(unavailable)"
    # Size breakdown of the known /tmp offenders. Done with an iterdir tally rather
    # than `du` in a subprocess: the glob patterns would never expand without a
    # shell, so `du` would just receive literal paths and return nothing.
    try:
        tmp = Path("/tmp")
        lines: list[str] = []
        for pattern in (".3cdc*", "pytest-of-*", "opencode"):
            for entry in sorted(tmp.glob(pattern)):
                lines.append(f"{_dir_size_h(entry)}\t{entry}")
        diagnosis["du_tmp"] = "\n".join(lines)
    except OSError:
        diagnosis["du_tmp"] = "(unavailable)"
    return diagnosis


def _dir_size_h(path: Path) -> str:
    """Total size of path (recursively, if a directory), formatted like `du -h`."""
    total = 0
    entries = (
        path.rglob("*") if path.is_dir() and not path.is_symlink() else iter((path,))
    )
    for p in entries:
        try:
            total += p.lstat().st_size
        except OSError:
            pass
    size = float(total)
    for unit in ("B", "K", "M", "G"):
        if size < 1024 or unit == "G":
            return f"{size:.0f}{unit}" if unit == "B" else f"{size:.1f}{unit}"
        size /= 1024
    return f"{size:.1f}G"


def _prompt_with_watchdog(
    client: HerdrClient,
    *,
    job_name: str,
    target: str,
    text: str,
    timeout_ms: int,
    markers: tuple[str, ...],
    prompt_text: str,
    agent_kind: str,
) -> AgentStatus | None:
    """Thin wrapper over `wait_loop.prompt_with_watchdog` (issue 056 §4: the loop moved
    out of this module so `pipeline_run` shares exactly one copy, and `runner`'s
    behaviour is unchanged). Retained as a named seam for the routine-job tests.

    `retry_delays_s=PROMPT_RETRY_DELAYS_S` reads this module's global at call time, so
    the long-standing `monkeypatch.setattr("herdr_routines.runner.PROMPT_RETRY_DELAYS_S", ...)`
    test seam keeps working unchanged — every one of those tests exists to collapse the
    backoff to zero, and silently ignoring the patch would make them assert nothing."""
    return prompt_with_watchdog(
        client,
        job_name=job_name,
        target=target,
        text=text,
        timeout_ms=timeout_ms,
        markers=markers,
        prompt_text=prompt_text,
        agent_kind=agent_kind,
        retry_delays_s=PROMPT_RETRY_DELAYS_S,
    )


def _wait_for_agent_ready(
    client: HerdrClient, target: str, *, timeout_s: float
) -> tuple[bool, str | None]:
    """Blocks until the agent reports interactive_ready, returning (True, None); once
    timeout_s elapses returns (False, last_error_text). `agent start` returns as soon as the
    process is detected, but the TUI needs another few seconds before typed input is delivered;
    prompting earlier makes the server-side agent.prompt fail (EmptyResponse), which
    _prompt_with_watchdog then retries via _is_retryable_prompt_error (terminal
    agent_prompt_failed only on exhaustion). Polling errors are swallowed and never escape
    this function — a transiently unreachable server (or a vanished `herdr` binary raising
    OSError) must not abort the wait nor break execute_run's never-raises contract; the last
    error's text accompanies the verdict so an eventual agent_not_interactive failure can be
    attributed to infrastructure rather than a slow agent."""
    deadline = time.monotonic() + timeout_s
    last_error: str | None = None
    while True:
        try:
            if client.agent_interactive_ready(target):
                return True, None
        except (HerdrCliError, OSError) as e:
            last_error = f"{type(e).__name__}: {e}"
        if time.monotonic() >= deadline:
            return False, last_error
        time.sleep(READY_POLL_INTERVAL_S)


def _capture_visible_tail(
    client: HerdrClient, target: str, *, reports_dir: Path, run_id: str
) -> str:
    """Best-effort failure-path diagnostic: read the working agent's visible screen via
    agent_read_visible (--source visible; recent-unwrapped is rejected while unsettled), write
    it to {run_id}.tail.txt when non-empty, and return whatever was read so callers can scan
    it for failure markers without a second read. Never raises."""
    try:
        tail = client.agent_read_visible(target, lines=200)
    except OSError:
        return ""
    if tail:
        try:
            (reports_dir / f"{run_id}.tail.txt").write_text(tail)
        except OSError:
            pass
    return tail


PromptEndKind = Literal["settled", "blocked", "unsettled", "quota", "prompt_error"]


@dataclass(frozen=True, slots=True)
class PromptEnd:
    """How one prompted agent ended. `reason` is the history reason, None only for
    `settled`. `tail` is non-empty only when the screen was already read and saved to
    `{run_id}.tail.txt`, so a caller need not read it again."""

    kind: PromptEndKind
    # None if the prompt never settled, or it settled on a status herdr's schema lacks.
    status: AgentStatus | None = None
    reason: str | None = None
    error: str | None = None
    tail: str = ""


def _save_tail(reports_dir: Path, run_id: str, tail: str) -> None:
    try:
        if tail:
            (reports_dir / f"{run_id}.tail.txt").write_text(tail)
    except OSError:
        pass


def _has_report(report_path: Path) -> bool:
    return report_path.exists() and report_path.stat().st_size > 0


def prompt_agent(
    client: HerdrClient,
    *,
    job: Job,
    job_name: str,
    target: str,
    prompt: str,
    report_path: Path,
    run_id: str,
) -> PromptEnd:
    """Prompt a started agent, wait for it and say how it ended: the one classifier for
    `execute_run` and the gated flows. It reads the screen where the verdict needs it and
    saves it next to `report_path`; it never closes a pane, nudges or reads a session id.
    `job_name` only labels log lines. Never raises."""
    markers = effective_failure_markers(job.failure_markers)
    reports_dir = report_path.parent

    def quota(
        marker: str, *, status: AgentStatus | None, tail: str, seen: str = ""
    ) -> PromptEnd:
        return PromptEnd(
            "quota",
            status=status,
            reason="quota_exhausted",
            error=f"failure marker matched: {marker!r}{seen}",
            tail=tail,
        )

    try:
        status = _prompt_with_watchdog(
            client,
            job_name=job_name,
            target=target,
            text=prompt,
            timeout_ms=job.timeout_ms,
            markers=markers,
            prompt_text=prompt,
            agent_kind=job.agent_kind,
        )
    except PromptWatchdogKilled as e:
        # The watchdog saw the marker on two consecutive polls; its own screen text is
        # the tail, so the pane is not read again (failure-reaping §8).
        _save_tail(reports_dir, run_id, e.screen_text)
        return quota(e.marker, status=None, tail=e.screen_text)
    except Exception as e:
        if not isinstance(e, HerdrCliError | OSError):
            log.exception("%s: prompt failed unexpectedly", job_name)
        # The wedge case: the prompt was delivered but the agent never settled (e.g. an
        # OpenCode quota modal retry-looping forever), so classify from the screen.
        tail = _capture_visible_tail(
            client, target, reports_dir=reports_dir, run_id=run_id
        )
        marker = _matched_failure_marker(tail, markers, prompt)
        if marker is not None:
            return quota(marker, status=None, tail=tail)
        return PromptEnd(
            "prompt_error", reason="agent_prompt_failed", error=str(e), tail=tail
        )

    if status == AGENT_STATUS_BLOCKED:
        # Capture a diagnostic tail, since the pane may not survive until a human looks
        # (manual close, host reboot). Uses agent_read_visible (visible source), which
        # succeeds while unsettled/blocked — one read, reused for the scan below.
        tail = _capture_visible_tail(
            client, target, reports_dir=reports_dir, run_id=run_id
        )
        # A quota wall is not an approval prompt: the agent cannot be unblocked by a
        # human. Only the opencode corpus is known; a marker in our own prompt is inert
        # (the screen echoes it).
        if job.agent_kind == OPENCODE_KIND:
            marker = _matched_failure_marker(tail, markers, prompt)
            if marker is not None:
                return quota(marker, status=status, tail=tail, seen=" (blocked screen)")
        return PromptEnd("blocked", status=status, reason="blocked", tail=tail)

    if status in SUCCESS_AGENT_STATUSES:
        # Issue 091: opencode 2's terminal quota screen exists only AFTER the wait returns.
        # Scanned only for a settle with no usable report; a written report is never
        # scanned. opencode only: that is the TUI the screens were captured from.
        if job.agent_kind == OPENCODE_KIND and not _has_report(report_path):
            marker, screen = settled_screen_marker(
                client, target=target, markers=markers, prompt_text=prompt
            )
            if marker is not None:
                _save_tail(reports_dir, run_id, screen)
                # A report can land while the scan reads: it wins.
                if not _has_report(report_path):
                    return quota(
                        marker, status=status, tail=screen, seen=" (settled screen)"
                    )
                return PromptEnd("settled", status=status, tail=screen)
        return PromptEnd("settled", status=status)

    # None is a status outside herdr's schema (the raw value went to the boundary warning
    # log in herdr._extract_status).
    return PromptEnd(
        "unsettled",
        status=status,
        reason="unsettled_status_unrecognized"
        if status is None
        else f"unsettled_status_{status}",
    )


def extract_prompt_excerpt(tail: str, *, max_chars: int = 300) -> str:
    """Best-effort extraction of a permission-prompt excerpt from an agent's visible
    screen tail for the blocked-notification body (issue 007). Agent-agnostic: scans
    for common permission-prompt keywords rather than agent-specific markers. Returns
    at most *max_chars* characters; returns "" when *tail* is empty or unparseable.
    Never fails — callers always get a valid string."""
    if not tail:
        return ""
    keywords = ("approve", "allow", "permission", "y/n", "[y/n]", "yes/no", "confirm")
    for line in reversed(tail.splitlines()):
        lower = line.strip().lower()
        if lower and any(kw in lower for kw in keywords):
            excerpt = line.strip()
            if len(excerpt) > max_chars:
                excerpt = excerpt[: max_chars - 3] + "..."
            return excerpt
    # No keyword match: return the last non-empty line (best-effort context).
    for line in reversed(tail.splitlines()):
        stripped = line.strip()
        if stripped:
            if len(stripped) > max_chars:
                return stripped[: max_chars - 3] + "..."
            return stripped
    return ""


def _close_run_pane(client: HerdrClient, *, job_name: str, pane_id: str) -> None:
    """Best-effort close of THIS run's pane. The pane was created by this very execute_run
    call, so closing it is ours to do — on a post-start failure, leaving it behind would wedge
    every future tick on agent_name_live, because a never-settled agent stays "working" and the
    stale-run reap only touches settled agents (docs/failure-reaping.md §1/§3.1); on a
    successful or no-report settle, closing it eagerly (rather than deferring to the next run's
    stale-pane reap) is what pane-lifecycle v2 for routine jobs relies on — see
    _capture_session_id for how inspection still works without the pane staying open. Never
    raises — mirrors execute_run's contract."""
    try:
        client.pane_close(pane_id)
    except Exception as e:  # noqa: BLE001 — best-effort close must never break execute_run's never-raises contract
        log.warning("%s: could not close run pane %s: %s", job_name, pane_id, e)


def _capture_session_id(client: HerdrClient, target: str) -> str | None:
    """Best-effort: the agent's underlying session id, captured before _close_run_pane closes
    its pane. A human can later resume and inspect the conversation via
    `herdr agent start <name> --kind <kind> --pane <fresh_pane> -- <model_flag> <model> -s
    <session_id>` (same mechanism the pipeline orchestrator uses for its own pl-4->pl-7 reuse,
    docs/pipeline/design.md) — this is what makes "keep the pane open for inspection" no longer
    necessary. Never raises."""
    try:
        return client.agent_session_id(target)
    except Exception as e:  # noqa: BLE001 — best-effort capture must never break execute_run's never-raises contract
        log.warning("could not capture session id for %s: %s", target, e)
        return None


def _attempt_report_nudge(
    client: HerdrClient, *, target: str, report_path: Path, agent_kind: str
) -> None:
    """One bounded, non-looping follow-up prompt to the same still-open agent for a settled
    idle/done run that produced no (or an empty) $ROUTINE_REPORT — issue 032. Real Pi history
    showed this is usually a free-tier model that did the real work but dropped the prompt's
    final "write the summary" step, not a job misconfiguration; retrying the whole job (issue
    008) isn't safe here because it risks duplicate side effects (e.g. a second review
    comment), so this asks only for the missing report and never repeats the job's original
    (possibly side-effecting) instructions. Raises HerdrCliError/OSError on failure or timeout
    exactly like the initial prompt send — the caller never retries this call; any exception
    here falls straight through to the existing no_report failure path.

    For opencode the nudge's own settle is also not final while background subagents run
    (issue 094), so it drains them too, within the same NUDGE_TIMEOUT_MS budget and
    without the marker scan (a bounded one-shot, not the main wait)."""
    prompt = (
        f"You appear to have finished without writing a summary to {report_path}. "
        "Write one now describing what you did."
    )
    deadline = time.monotonic() + NUDGE_TIMEOUT_MS / 1000
    status = client.agent_prompt_wait(
        target=target, text=prompt, timeout_ms=NUDGE_TIMEOUT_MS
    )
    drain_opencode_background(
        client,
        job_name=target,
        target=target,
        agent_kind=agent_kind,
        status=status,
        deadline=deadline,
    )


def default_reports_dir() -> Path:
    import os

    plugin_dir = os.environ.get("HERDR_PLUGIN_STATE_DIR")
    base = (
        Path(plugin_dir)
        if plugin_dir
        else Path.home() / ".local" / "state" / "herdr-routines"
    )
    return base / "reports"


def make_run_id(job_name: str, scheduled_for: datetime) -> str:
    return f"{job_name}-{scheduled_for.astimezone(UTC).strftime('%Y%m%dT%H%M%SZ')}"


def build_branch_name(job_name: str, run_id: str) -> str:
    # Keep everything past "<job_name>-" (not just the trailing "-"-segment via rsplit):
    # a fallback retry's run_id is "<job_name>-fallback-<timestamp>", and truncating to the
    # last segment collapsed it to the same timestamp suffix as the primary attempt whenever
    # the primary and fallback shared the same second (near-certain in production, since the
    # timer fires on :00 boundaries — see test_fallback_retry_uses_a_distinct_branch_in_worktree_mode).
    # Keeping the full remainder makes the branch name injective in run_id instead of relying
    # on the clock to differ.
    suffix = run_id.removeprefix(f"{job_name}-")
    return f"auto/{job_name}-{suffix}"


def substitute_prompt(
    prompt_template: str,
    *,
    report_path: Path,
    job_name: str,
    run_id: str,
    findings_path: Path | None = None,
    target: VerifyTarget | None = None,
    review_file: Path | None = None,
) -> str:
    resolved = (
        prompt_template.replace("$ROUTINE_REPORT", str(report_path))
        .replace("$ROUTINE_JOB", job_name)
        .replace("$ROUTINE_RUN_ID", run_id)
    )
    # A review-gated target writes its review next to its report.  The default is useful
    # to dry-run output and prompt tests too; a placed multi-target run can override it.
    resolved = resolved.replace(
        "$ROUTINE_REVIEW_FILE",
        str(review_file or report_path.with_suffix(".review.json")),
    )
    # $ROUTINE_FINDINGS only resolves for audit jobs (issue 057); the placeholder is left
    # verbatim elsewhere rather than replaced with an empty/None string, so a non-audit
    # prompt that happens to contain it fails loudly instead of silently pointing nowhere.
    if findings_path is not None:
        resolved = resolved.replace("$ROUTINE_FINDINGS", str(findings_path))
    # $ROUTINE_TARGET resolves only when a selector picked one (issue 073), same rule.
    # $ROUTINE_TARGET_URL goes first: `$ROUTINE_TARGET` is a prefix of it.
    if target is not None:
        resolved = resolved.replace("$ROUTINE_TARGET_URL", target.url).replace(
            "$ROUTINE_TARGET", target.ref
        )
    return resolved


def _best_effort_tmp_diagnosis(reports_dir: Path, run_id: str) -> TmpDiagnosis | None:
    """Best-effort /tmp diagnosis appended to the tail file. Returns None on total failure
    so RunOutcome.diagnosis stays clean."""
    try:
        diagnosis = diagnose_tmp()
        # Append diagnosis to the tail file for post-mortem visibility.
        tail_path = reports_dir / f"{run_id}.tail.txt"
        try:
            reports_dir.mkdir(parents=True, exist_ok=True)
            with tail_path.open("a") as f:
                f.write("\n--- /tmp diagnosis ---\n")
                f.write(f"tmp_full: {diagnosis.get('tmp_full', False)}\n")
                if diagnosis.get("df_tmp"):
                    f.write(f"df -h /tmp:\n{diagnosis['df_tmp']}\n")
                if diagnosis.get("du_tmp"):
                    f.write(f"du summary:\n{diagnosis['du_tmp']}\n")
        except OSError:
            pass
        return diagnosis
    except Exception:  # noqa: BLE001
        return None


class _CommonOutcomeFields(TypedDict):
    """The fields `execute_run` fills in identically for every terminal outcome, so they can
    be splatted into RunOutcome without restating nine keyword arguments at six call sites.
    A plain dict widens to its join type (`float | int | str | None`) and mypy then rejects
    every `**common`; a TypedDict keeps each key's own type. Erased at runtime."""

    run_id: str
    agent_name: str | None
    pane_id: str | None
    branch: str | None
    final_agent_status: str | None
    report_written: bool
    report_bytes: int
    report_path: str | None
    duration_seconds: float | None
    reaped_stale_agent: bool


RunState = Literal["done", "failed", "interrupted_unknown"]


@dataclass(frozen=True, slots=True)
class TargetPlacement:
    """Where one target of a multi-target routine run happens (issue 076): the worktree the
    caller made for it, the agent's name there, its own report and review files, and what
    the `review_posted` gate should look for."""

    workdir: Path
    agent_name: str
    report_path: Path
    review_file: Path | None = None
    marker: str | None = None
    trusted_authors: TrustedAuthors | None = None


@dataclass(frozen=True, slots=True)
class RunOutcome:
    state: RunState  # see docs/plan-v1.md §4
    run_id: str
    reason: str | None = None
    error: str | None = None
    agent_name: str | None = None
    pane_id: str | None = None
    branch: str | None = None
    final_agent_status: str | None = None
    report_written: bool = False
    report_bytes: int = 0
    report_path: str | None = None
    duration_seconds: float | None = None
    session_id: str | None = None
    nudged: bool = False  # issue 032: a no_report settle got one follow-up prompt
    resigned_commits: int = (
        0  # unsigned commits on the pushed branch, re-signed after run
    )
    diagnosis: TmpDiagnosis | None = None  # issue 027: /tmp disk diagnosis
    reaped_stale_agent: bool = (
        False  # issue 051: force-closed a prior run's blocked agent
    )
    visible_tail: str | None = (
        None  # issue 007: captured visible screen for blocked notification
    )
    verify: tuple[VerifyResult, ...] = ()  # issue 071: post-run verify gate results


def build_dry_run_argv(job: Job, *, run_id: str) -> list[list[str]]:
    """The `herdr` command sequence `run --dry-run` prints for pane creation and agent
    start/prompt, without executing anything. Kept in lockstep with `execute_run` below
    by sharing branch/prompt construction helpers. The pre-start reap probe (`agent list`
    + `pane close`) is intentionally omitted from dry-run output — it is a best-effort
    cleanup of our own previous settled pane and not part of the run's core argv."""
    report_path = default_reports_dir() / f"{run_id}.md"
    # A routine with no prompt still sends an empty one (it fails as agent_prompt_failed).
    prompt = substitute_prompt(
        job.prompt or "", report_path=report_path, job_name=job.name, run_id=run_id
    )

    argv: list[list[str]] = []
    if job.workspace == "worktree":
        branch = build_branch_name(job.name, run_id)
        argv.append(
            [
                "herdr",
                "worktree",
                "create",
                "--cwd",
                str(job.repo),
                "--branch",
                branch,
                "--base",
                job.base,
                "--no-focus",
                "--label",
                job.name,
            ]
        )
    else:
        argv.append(
            [
                "herdr",
                "tab",
                "create",
                "--cwd",
                str(job.repo),
                "--no-focus",
                "--label",
                job.name,
            ]
        )

    session_id: str | None = None
    if job.agent_kind == OPENCODE_KIND and job.model is not None:
        # opencode 2 has no model flag: the real run creates the session first
        # (HerdrClient._opencode_create_session) and opens the TUI on it.
        session_id = "<session_id>"
        argv.append(
            [
                "opencode",
                "api",
                *opencode_session_create_args(job.model, "<pane_cwd>"),
            ]
        )
    argv.append(
        [
            "herdr",
            *build_agent_start_args(
                name=job.agent_name,
                kind=job.agent_kind,
                pane_id="<pane_id>",
                start_timeout_ms=job.start_timeout_ms,
                model=job.model,
                session_id=session_id,
            ),
        ]
    )
    argv.append(
        [
            "herdr",
            "agent",
            "prompt",
            job.agent_name,
            prompt,
            "--wait",
            "--timeout",
            str(job.timeout_ms),
        ]
    )
    return argv


def _is_agent_name_taken(error: Exception) -> bool:
    """The `herdr agent start` failure that means a prior run's agent still holds this
    recurring name (issue 051). Matched on the server error body's `code` first, with a
    message-substring fallback for a body-less shape."""
    if not isinstance(error, HerdrCliError):
        return False
    if _error_body_code(error) == "agent_name_taken":
        return True
    return "is already used" in str(error)


def _start_agent_reaping_stale_collision(
    client: HerdrClient,
    job: Job,
    *,
    pane_id: str,
    session_id: str | None = None,
    agent_name: str | None = None,
) -> bool:
    """Start `agent_name` (default `job.agent_name`) on `pane_id`. If the start fails
    because a prior run's blocked/unknown agent still holds the name (issue 051 — nothing answers a cron job's
    blocked prompt, so it wedges every subsequent run), force-close that agent's pane and
    retry the start exactly once. Returns True iff a stale agent was reaped. Propagates
    the start error unchanged when the collision is not reapable (agent still working, or
    the retry also failed) — the caller's existing failure handling takes it from there.

    `session_id` is threaded through the same `partial` (issue 056 §8) so the reaped-retry
    resumes a conversation rather than starting cold; routine jobs never pass one, but the
    parameter has to live here or a caller that did would silently start a fresh session."""
    agent_name = agent_name or job.agent_name
    start = partial(
        client.agent_start,
        name=agent_name,
        kind=job.agent_kind,
        pane_id=pane_id,
        start_timeout_ms=job.start_timeout_ms,
        model=job.model,
        session_id=session_id,
    )
    try:
        start()
        return False
    except (HerdrCliError, OSError, ValueError) as first_error:
        if not _is_agent_name_taken(first_error):
            raise
        try:
            stale = client.sticky_agent_pane(agent_name)
        except HerdrCliError, OSError:
            stale = None
        if stale is None:
            raise
        stale_pane, stale_status = stale
        log.warning(
            "%s: agent name %s is held by a %s agent (pane %s) from a prior run — "
            "force-closing it and retrying start once (issue 051)",
            job.name,
            agent_name,
            stale_status,
            stale_pane,
        )
        client.pane_close(stale_pane)
        start()  # a second collision here is a real failure — let it propagate
        return True


def execute_run(
    job: Job,
    client: HerdrClient,
    *,
    run_id: str,
    gh: GhClient | None = None,
    trusted_review_authors: tuple[str, ...] = DEFAULT_TRUSTED_REVIEW_AUTHORS,
    target: VerifyTarget | None = None,
    placement: TargetPlacement | None = None,
) -> RunOutcome:
    """Runs one job to completion (or failure) against a real or faked HerdrClient. Never
    raises — every failure mode is captured in the returned RunOutcome so `tick.py` can always
    write a terminal history record. (A `job.model` unsupported for `job.agent_kind` would raise
    `ValueError` from `agent_start`, but `config_file.py` already rejects that combination at load
    time, so it can't reach here.)

    `placement` (issue 076) is a multi-target run's one target: the caller has already made
    the worktree, so this skips the repo sync and the branch, runs the agent in
    `placement.workdir` under `placement.agent_name`, and always closes the pane after."""
    started_at = datetime.now(UTC)
    report_path = (
        placement.report_path
        if placement is not None
        else default_reports_dir() / f"{run_id}.md"
    )
    # A review-gated run with a target known to code owns the review file: the agent
    # writes it, then code publishes it before the verify gates run.  A target parsed
    # only from the report is deliberately outside this path — code did not know the
    # target before the agent started, so it cannot safely choose a review file.
    review_file: Path | None = None
    if "review_posted" in job.verify and target is not None:
        review_file = (
            placement.review_file
            if placement is not None and placement.review_file is not None
            else report_path.with_suffix(".review.json")
        )
    agent_name = placement.agent_name if placement is not None else job.agent_name
    # A placed run's pane sits in a worktree that is removed right after, so it is closed
    # whatever `workspace` says; a root-mode job otherwise leaves its pane in the ambient tab.
    owns_pane = placement is not None or job.workspace != "root"
    branch = (
        build_branch_name(job.name, run_id)
        if job.workspace == "worktree" and placement is None
        else None
    )

    # Ensure the repo checkout exists (clone-if-missing / fetch) before any worktree
    # or tab creation. A placed run's checkout was prepared per target by the caller.
    try:
        if placement is None:
            ensure_repo(job)
    except CheckoutBusy:
        # Contention with another dispatch, not a run failure (issue 079): the callers in
        # tick.py turn this into a `skipped`/`checkout_busy` record rather than a failure.
        raise
    except (RuntimeError, OSError) as e:
        return RunOutcome(
            state="failed",
            run_id=run_id,
            reason="clone_failed"
            if not (job.repo / ".git").exists()
            else "repo_sync_failed",
            error=str(e),
            branch=branch,
        )

    try:
        report_path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        return RunOutcome(
            state="failed",
            run_id=run_id,
            reason="report_dir_creation_failed",
            error=str(e),
            branch=branch,
        )

    if review_file is not None:
        try:
            # A review left by an earlier attempt must never be posted as this attempt's
            # review.  Delete it before the agent starts, not between settle and post.
            review_file.unlink(missing_ok=True)
        except OSError as e:
            return RunOutcome(
                state="failed",
                run_id=run_id,
                reason="review_file_cleanup_failed",
                error=f"{review_file}: {e}",
                branch=branch,
            )

    # A routine with no prompt still sends an empty one (it fails as agent_prompt_failed).
    prompt = substitute_prompt(
        job.prompt or "",
        report_path=report_path,
        job_name=job.name,
        run_id=run_id,
        target=target,
        review_file=review_file,
    )

    # A recurring job reuses one agent name, and every settled terminal path below now closes
    # its own pane eagerly (pane-lifecycle v2 for routine jobs — a human can resume-and-inspect
    # via the captured session_id instead of the pane needing to stay open, see
    # _capture_session_id). This pre-run check is now just a defensive fallback for panes that
    # outlived that eager close (a close that itself failed, or a pane from before this fix):
    # only when its agent is settled to idle/done (never working/blocked/unknown), never
    # for workspace:root jobs (their tab lives in the shared ambient workspace), and
    # closing only the single pane (not the whole workspace) to preserve sibling tabs.
    if owns_pane:
        try:
            stale_pane = client.settled_agent_pane(agent_name)
            if stale_pane is not None:
                client.pane_close(stale_pane)
                log.info(
                    "%s: closed stale pane %s from previous run",
                    job.name,
                    stale_pane,
                )
        except Exception as e:  # noqa: BLE001 — best-effort reap must never break execute_run's never-raises contract
            log.warning("%s: could not reap previous pane: %s", job.name, e)

    try:
        if placement is not None:
            pane_id = client.tab_create(cwd=str(placement.workdir), label=agent_name)
        elif job.workspace == "worktree":
            pane_id = client.worktree_create(
                cwd=str(job.repo), branch=branch or "", base=job.base, label=job.name
            )
        else:
            pane_id = client.tab_create(cwd=str(job.repo), label=job.name)
    except (HerdrCliError, OSError) as e:
        return RunOutcome(
            state="failed",
            run_id=run_id,
            reason="pane_creation_failed",
            error=str(e),
            branch=branch,
        )

    try:
        reaped_stale_agent = _start_agent_reaping_stale_collision(
            client, job, pane_id=pane_id, agent_name=agent_name
        )
    except (HerdrCliError, OSError, ValueError) as e:
        # Our pane, dead run: leave nothing behind to wedge later ticks on agent_name_live
        # (docs/failure-reaping.md §3.1).
        _capture_visible_tail(
            client, agent_name, reports_dir=report_path.parent, run_id=run_id
        )
        _close_run_pane(client, job_name=job.name, pane_id=pane_id)
        diagnosis = _best_effort_tmp_diagnosis(report_path.parent, run_id)
        return RunOutcome(
            state="failed",
            run_id=run_id,
            reason="tmp_full"
            if diagnosis and diagnosis.get("tmp_full")
            else "agent_start_failed",
            error=str(e),
            pane_id=pane_id,
            branch=branch,
            diagnosis=diagnosis,
        )

    # The prompt must not race the TUI's own startup (see _wait_for_agent_ready): reuse
    # start_timeout_ms as the readiness bound since both describe "how long agent startup
    # may take". All poll errors are handled inside the wait, so nothing escapes this call.
    ready, last_poll_error = _wait_for_agent_ready(
        client, agent_name, timeout_s=job.start_timeout_ms / 1000
    )
    if not ready:
        error = (
            f"agent {agent_name} did not report interactive_ready within "
            f"{job.start_timeout_ms}ms of start"
        )
        if last_poll_error:
            error = f"{error}; last poll error: {last_poll_error}"
        _capture_visible_tail(
            client, agent_name, reports_dir=report_path.parent, run_id=run_id
        )
        _close_run_pane(client, job_name=job.name, pane_id=pane_id)
        diagnosis = _best_effort_tmp_diagnosis(report_path.parent, run_id)
        return RunOutcome(
            state="failed",
            run_id=run_id,
            reason="tmp_full"
            if diagnosis and diagnosis.get("tmp_full")
            else "agent_not_interactive",
            error=error,
            agent_name=agent_name,
            pane_id=pane_id,
            branch=branch,
            diagnosis=diagnosis,
            reaped_stale_agent=reaped_stale_agent,
        )

    end = prompt_agent(
        client,
        job=job,
        job_name=job.name,
        target=agent_name,
        prompt=prompt,
        report_path=report_path,
        run_id=run_id,
    )
    if end.status is None and end.kind != "unsettled":
        # The prompt never settled: close our pane now, or every later tick skips this job
        # while herdr still reports the agent live (docs/failure-reaping.md §1).
        _close_run_pane(client, job_name=job.name, pane_id=pane_id)
        return RunOutcome(
            state="failed",
            run_id=run_id,
            reason=end.reason,
            error=end.error,
            agent_name=agent_name,
            pane_id=pane_id,
            branch=branch,
            reaped_stale_agent=reaped_stale_agent,
        )

    settled_status = end.status
    report_written = report_path.exists()
    report_bytes = report_path.stat().st_size if report_written else 0

    common: _CommonOutcomeFields = {
        "run_id": run_id,
        "agent_name": agent_name,
        "pane_id": pane_id,
        "branch": branch,
        "final_agent_status": settled_status,
        "report_written": report_written,
        "report_bytes": report_bytes,
        "report_path": str(report_path) if report_written else None,
        "duration_seconds": (datetime.now(UTC) - started_at).total_seconds(),
        "reaped_stale_agent": reaped_stale_agent,
    }

    if settled_status == AGENT_STATUS_BLOCKED:
        # A quota wall lets routine_flow's same-tick fallback fire. Without a marker the
        # pane stays open for inspection.
        if end.kind == "quota":
            blocked_session_id = None
            if owns_pane:
                # Root-mode panes are never auto-closed; for our own pane capture the resume
                # handle before closing, or the next run's agent_start hits agent_name_taken.
                blocked_session_id = _capture_session_id(client, agent_name)
                _close_run_pane(client, job_name=job.name, pane_id=pane_id)
            return RunOutcome(
                state="failed",
                reason=end.reason,
                error=end.error,
                visible_tail=end.tail,
                session_id=blocked_session_id,
                **common,
            )
        return RunOutcome(
            state="failed", reason=end.reason, visible_tail=end.tail, **common
        )

    if settled_status == AGENT_STATUS_UNKNOWN:
        # An unresolvable settle status maps to the same terminal state as a crashed/killed
        # tick (docs/plan-v1.md §4's state machine), not a plain "failed" — stale-run recovery
        # already treats interrupted_unknown as the "we don't know what happened" bucket.
        return RunOutcome(state="interrupted_unknown", reason=end.reason, **common)

    if end.kind == "unsettled":
        # "working" here means agent_prompt_wait's --wait settled on something that isn't a
        # completion signal — treat as interrupted/unclear rather than success, and close our
        # pane: herdr still classifies the agent as live, so leaving it behind wedges the job
        # exactly like the prompt-failed path (docs/failure-reaping.md §3.1). Capture a
        # diagnostic tail via visible source before close (issue 033).
        _capture_visible_tail(
            client, agent_name, reports_dir=report_path.parent, run_id=run_id
        )
        _close_run_pane(client, job_name=job.name, pane_id=pane_id)
        return RunOutcome(state="failed", reason=end.reason, **common)

    # What is left is a settled idle/done agent. Before closing our pane (issue
    # 032): a settle with no report, or an empty one, gets exactly one bounded follow-up
    # prompt to the same still-open agent asking it to write the summary it skipped — real Pi
    # history showed this is usually a free-tier model dropping the prompt's last step, not a
    # job failure. This must happen before _close_run_pane below (worktree mode) or the agent
    # would no longer be reachable; root-mode jobs never close their pane either way, so the
    # nudge applies identically there. Not on a quota wall: the model cannot answer.
    nudged = False
    if (not report_written or report_bytes == 0) and end.kind != "quota":
        nudged = True
        try:
            _attempt_report_nudge(
                client,
                target=agent_name,
                report_path=report_path,
                agent_kind=job.agent_kind,
            )
        except (HerdrCliError, OSError) as e:
            # Never loop: any nudge failure/timeout falls straight through to the existing
            # no_report path below, exactly as if the nudge had never been attempted.
            log.warning("%s: no_report nudge failed: %s", job.name, e)
        report_written = report_path.exists()
        report_bytes = report_path.stat().st_size if report_written else 0
        common["report_written"] = report_written
        common["report_bytes"] = report_bytes
        common["report_path"] = str(report_path) if report_written else None
        # The nudge can itself take real wall-clock time (up to NUDGE_TIMEOUT_MS); reflect
        # it in the recorded duration rather than the pre-nudge snapshot taken above.
        common["duration_seconds"] = (datetime.now(UTC) - started_at).total_seconds()

    # Bounded visible-tail capture (issue 011): placed after the nudge so the tail
    # reflects the nudge's final screen if the nudge ran, matching spec v2 L33. A matched
    # settle scan already persisted its own last read as the tail, so skip the extra read.
    if not end.tail:
        _capture_visible_tail(
            client, agent_name, reports_dir=report_path.parent, run_id=run_id
        )

    # Pane-lifecycle v2: close our own pane now instead of leaving it for the next run's
    # stale-pane reap (root-mode jobs share the ambient workspace and are never auto-closed,
    # same guard as the pre-run reap above; skip capturing a session id too, since there's
    # nothing to resume-and-inspect for a pane that's never closed). Session id is captured
    # before closing since a closed pane's agent record won't answer `agent get` afterwards.
    session_id: str | None = None
    if owns_pane:
        session_id = _capture_session_id(client, agent_name)
        _close_run_pane(client, job_name=job.name, pane_id=pane_id)

    # An agent can push unsigned commits however the clone is configured (`git -c
    # commit.gpgsign=false` overrides it — PR #140), and the rulesets then block the merge.
    # Re-sign in code after the agent is done; best-effort, never fails the run.
    resigned_commits = 0
    if branch is not None:
        try:
            resigned_commits = resign_unsigned_branch(
                job.repo, branch=branch, base=job.base
            )
        except (ResignError, OSError, subprocess.TimeoutExpired) as e:
            log.warning("%s: could not re-sign %s: %s", job.name, branch, e)

    if not report_written or report_bytes == 0:
        # Direct response to the research repo's standing pattern that unattended scheduled
        # runs fail silently and plausibly (docs/plan-v1.md §6): a clean settle with no report,
        # or an empty one, is not "done" — even after the one-shot nudge above.
        if end.kind == "quota":
            # The settle-time screen confirmed an exhausted model: classify it so routine_flow's
            # same-tick fallback can fire instead of asking the dead model for a report.
            return RunOutcome(
                state="failed",
                reason=end.reason,
                error=end.error,
                session_id=session_id,
                nudged=nudged,
                resigned_commits=resigned_commits,
                **common,
            )
        return RunOutcome(
            state="failed",
            reason="no_report",
            session_id=session_id,
            nudged=nudged,
            resigned_commits=resigned_commits,
            **common,
        )

    verify_gh: GhClient | None = gh
    if job.verify and verify_gh is None:
        verify_gh = RealGhClient()

    # The agent writes the review; code publishes it.  This happens after the report
    # checks but before the verify gates, so `review_posted` can pass by construction and
    # an invalid/missing file fails with its own deterministic reason.
    if review_file is not None and target is not None:
        publisher_gh = verify_gh if verify_gh is not None else RealGhClient()
        try:
            result = publish_review(
                publisher_gh,
                owner=target.owner,
                repo=target.repo,
                number=target.number,
                review_file=review_file,
                clear_label=PENDING_REVIEW_LABEL,
                ensure_marker=placement.marker if placement else None,
            )
        except ReviewPublishError as e:
            # Code never sent the review, so nothing can be on the PR: a separate reason
            # keeps one failed PR read from using up the target's attempt budget.
            not_sent = e.reason == "review_post_failed" and not e.post_attempted
            common["duration_seconds"] = (
                datetime.now(UTC) - started_at
            ).total_seconds()
            return RunOutcome(
                state="failed",
                reason="review_post_not_attempted" if not_sent else e.reason,
                error=e.detail,
                session_id=session_id,
                nudged=nudged,
                resigned_commits=resigned_commits,
                **common,
            )
        for note in result.notes:
            log.warning("%s: review published with note: %s", job.name, note)
        common["duration_seconds"] = (datetime.now(UTC) - started_at).total_seconds()

    # Post-run verify gates (issue 071): the report is the agent's word, the gates are
    # what proves it. Only after the no_report check, so a missing report keeps its own
    # reason; the gh client is built only for a job that lists a gate.
    verify_results: tuple[VerifyResult, ...] = ()
    if job.verify:
        verify_results = run_verify_gates(
            job.verify,
            VerifyContext(
                job=job,
                run_id=run_id,
                started_at=started_at,
                report_path=report_path,
                gh=verify_gh if verify_gh is not None else RealGhClient(),
                trusted_review_authors=trusted_review_authors,
                target=target,
                trusted_authors=placement.trusted_authors if placement else None,
                marker=placement.marker if placement else None,
            ),
        )
    failed_gate = next((r for r in verify_results if not r.passed), None)
    if failed_gate is not None:
        # Not retryable (verify_failed:* is outside VALID_RETRY_REASONS): a retry could
        # post a second review, the same duplicate-side-effect risk as issue 032.
        return RunOutcome(
            state="failed",
            reason=f"verify_failed:{failed_gate.gate}",
            session_id=session_id,
            nudged=nudged,
            resigned_commits=resigned_commits,
            verify=verify_results,
            **common,
        )

    return RunOutcome(
        state="done",
        session_id=session_id,
        nudged=nudged,
        resigned_commits=resigned_commits,
        verify=verify_results,
        **common,
    )
