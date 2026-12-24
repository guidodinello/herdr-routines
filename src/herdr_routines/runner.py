"""Orchestrates one job run: creates the pane, starts the agent, sends the prompt, verifies the
result, and writes the terminal history record. See docs/plan-v1.md §6 for the report-file
contract and the post-run verification rationale.
"""

import logging
import subprocess
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal, TypedDict

from herdr_routines.agent_run import (
    TmpDiagnosis,
    _attempt_report_nudge,
    _best_effort_tmp_diagnosis,
    _capture_session_id,
    _capture_visible_tail,
    _close_run_pane,
    _start_agent_reaping_stale_collision,
    _wait_for_agent_ready,
    prompt_agent,
)
from herdr_routines.config import (
    DEFAULT_TRUSTED_REVIEW_AUTHORS,
    OPENCODE_KIND,
    Job,
)
from herdr_routines.github import GhClient, RealGhClient, TrustedAuthors
from herdr_routines.herdr import (
    AGENT_STATUS_BLOCKED,
    AGENT_STATUS_UNKNOWN,
    HerdrClient,
    HerdrCliError,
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

log = logging.getLogger(__name__)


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
