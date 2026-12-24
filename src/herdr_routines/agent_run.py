"""Runs one agent in one pane: open it, start the agent, wait until it is ready, send the
prompt, work out how it ended, save the screen and close the pane (issue 109).
"""

import logging
import subprocess
import time
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Final, Literal, NotRequired, TypedDict

from herdr_routines.config import OPENCODE_KIND, Job
from herdr_routines.herdr import (
    AGENT_STATUS_BLOCKED,
    SETTLED_AGENT_STATUSES,
    AgentStatus,
    HerdrClient,
    HerdrCliError,
    PromptWatchdogKilled,
)
from herdr_routines.wait_loop import (
    PROMPT_RETRY_DELAYS_S,
    drain_opencode_background,
    prompt_with_watchdog,
    settled_screen_marker,
)
from herdr_routines.wait_loop import (
    error_body_code as _error_body_code,
)
from herdr_routines.wait_loop import (
    matched_failure_marker as _matched_failure_marker,
)

log = logging.getLogger(__name__)

# Settle states that count as success for a scheduled (never-focused) run. Both are included
# because "idle" is what was empirically observed on herdr 0.8.2 for a never-focused pane, and
# "done" is kept in case SKILL.md's seen/unseen distinction applies under some other condition
# not exercised by the step-5 probe. See docs/plan-v1.md.
SUCCESS_AGENT_STATUSES: Final[frozenset[AgentStatus]] = SETTLED_AGENT_STATUSES


# How often _wait_for_agent_ready re-checks `agent get` while waiting for the agent's TUI to
# accept typed input. Module-level so tests can zero it out.
READY_POLL_INTERVAL_S = 1.0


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
