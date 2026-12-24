"""The `kind: gated` base-target flow: run the checks on the base branch and open a fix
PR when they fail.

Split out of `tick.py` (issue 060).
"""

import subprocess
from datetime import datetime
from pathlib import Path

from logger import get_logger

from herdr_routines.agent_run import (
    AgentTask,
    NewTab,
    has_report,
    run_agent_with_fallback,
)
from herdr_routines.auto_fix import (
    build_base_fix_prompt,
    build_gate_worker_agent_name,
    consecutive_base_gate_failures,
    run_checks,
)
from herdr_routines.config import (
    Job,
)
from herdr_routines.dispatch_common import (
    _WORKER_FAILED_REASONS,
    Occurrence,
    _add_worktree,
    _cleanup_worktree,
    _fallback_note,
    quota_note,
)
from herdr_routines.endings import EndState, Notice, Run
from herdr_routines.herdr import HerdrClient
from herdr_routines.history import HistoryExtra, default_reports_dir
from herdr_routines.reasons import Reason, ReasonText
from herdr_routines.repos import (
    CheckoutBusy,
    ensure_repo,
)

log = get_logger(__name__)


def _process_base_target(
    job: Job,
    history_path: Path,
    *,
    client: HerdrClient,
    now: datetime,
    occurrence: Occurrence,
) -> tuple[str, bool]:
    """Base-target gate: create worktree at base, run command checks, dispatch fix agent on failure."""
    from herdr_routines.runner import (
        build_branch_name,
        substitute_prompt,
    )

    run = Run(job, history_path, client, now, occurrence)
    run_id = occurrence.run_id
    checks = job.require_checks()
    gate_branch = build_branch_name(job.name, run_id)

    attempt = consecutive_base_gate_failures(history_path, job.name)

    # Ensure repo checkout before any worktree creation
    try:
        ensure_repo(job)
    except CheckoutBusy:
        # Contention, not a failed run (issue 079): let the dispatch turn it into a
        # `skipped`/`checkout_busy` record under the occurrence's trigger.
        raise
    except (RuntimeError, OSError) as e:
        reason: Reason | ReasonText = (
            "clone_failed" if not (job.repo / ".git").exists() else "repo_sync_failed"
        )
        return run.end(
            "failed",
            reason,
            error=str(e),
            facts=HistoryExtra(gate="failed", target="base"),
        )

    wt_path = Path(job.repo) / ".worktrees" / f"gate-{run_id}"
    try:
        _add_worktree(job.repo, wt_path, job.base)
    except Exception as e:  # noqa: BLE001
        return run.end(
            "failed",
            "worktree_creation_failed",
            error=str(e),
            facts=HistoryExtra(gate="failed", target="base", gate_branch=gate_branch),
        )

    gate_outcome = run_checks(checks, cwd=str(wt_path))

    try:
        subprocess.run(
            ["git", "-C", str(job.repo), "worktree", "remove", "--force", str(wt_path)],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except Exception:  # noqa: BLE001, S110
        pass

    if gate_outcome.passed:
        return run.end(
            "done",
            facts=HistoryExtra(
                gate="passed",
                target="base",
                gate_branch=gate_branch,
                gate_output_path=None,
            ),
            summary=f"{job.name}: done (gate passed)",
        )

    # The budget limits fix-agent dispatches, not gate runs: a passing gate above
    # still records `passed` and resets it, so only a failing gate is skipped here.
    if attempt >= job.max_attempts_per_target:
        return run.end(
            "skipped",
            "max_attempts_exceeded",
            facts=HistoryExtra(gate_branch=gate_branch, attempt=attempt),
        )

    def fail(
        reason: Reason,
        *,
        error: str | None,
        pane_id: str | None = None,
        fallback_model: str | None = None,
    ) -> tuple[str, bool]:
        """End a fix run whose agent never settled."""
        facts = HistoryExtra(gate="failed", target="base", gate_branch=gate_branch)
        if pane_id is not None:
            facts["pane_id"] = pane_id
        if fallback_model is not None:
            facts["fallback_model"] = fallback_model
        return run.end("failed", reason, error=error, facts=facts)

    gate_output_path = default_reports_dir() / f"{run_id}-gate-output.txt"
    try:
        gate_output_path.parent.mkdir(parents=True, exist_ok=True)
        gate_output_path.write_text(gate_outcome.combined_output)
    except OSError:
        pass

    agent_name = build_gate_worker_agent_name(job.name, run_id)
    report_path = default_reports_dir() / f"{run_id}.md"

    try:
        report_path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        return fail("report_dir_creation_failed", error=str(e))

    prompt_text = job.prompt or build_base_fix_prompt(
        job_name=job.name,
        gate_output=gate_outcome.combined_output,
        base=job.base,
        report_path=str(report_path),
        checks=checks,
    )
    prompt_text = substitute_prompt(
        prompt_text, report_path=report_path, job_name=job.name, run_id=run_id
    )

    fix_wt_path = Path(job.repo) / ".worktrees" / f"fix-{run_id}"
    try:
        _add_worktree(job.repo, fix_wt_path, job.base)
    except Exception as e:  # noqa: BLE001
        return fail("worktree_creation_failed", error=str(e))

    end = run_agent_with_fallback(
        client,
        AgentTask(
            job=job,
            name=agent_name,
            place=NewTab(fix_wt_path, agent_name),
            prompt=prompt_text,
            proof_path=report_path,
            tail_id=run_id,
            timeout_ms=job.timeout_ms,
        ),
        # Writing the report is the worker's last step.
        already_done=lambda _: has_report(report_path),
    )
    _cleanup_worktree(job.repo, fix_wt_path)
    # A quota wall that stopped the agent still writes the full row below.
    if end.kind in ("no_pane", "start_failed", "not_ready", "prompt_error"):
        return fail(
            _WORKER_FAILED_REASONS[end.kind],
            error=end.error,
            pane_id=end.pane_id,
            fallback_model=end.fallback_model,
        )

    report_written = report_path.exists()

    state: EndState = "done" if end.kind == "settled" else "failed"
    # `end.reason` is why the run failed (`quota_exhausted`, `blocked`,
    # `unsettled_status_*`); a settled agent's run is still the record of a failed gate.
    # With no settle gates to overrule it, a quota marker wins here (issue 105).
    reason = end.reason or "gate_failed"
    facts = HistoryExtra(
        gate="failed",
        target="base",
        gate_branch=gate_branch,
        failed_checks=gate_outcome.combined_output,
        gate_output_path=str(gate_output_path) if gate_output_path.exists() else None,
        branch=gate_branch,
        pane_id=end.pane_id,
        report_path=str(report_path) if report_written else None,
        report_written=report_written,
        final_agent_status=end.status,
        session_id=end.session_id,
    )
    if end.fallback_model is not None:
        facts["fallback_model"] = end.fallback_model

    if state == "failed":
        body: str | None = None
        if end.kind == "quota":
            body = f"{reason}; {gate_branch}: {end.error}; {quota_note(now)}"
        notice = Notice(body=body)
    else:
        # Reaching here means the gate check failed above (gate_outcome.passed was
        # False — otherwise this function already returned at the "gate passed" branch)
        # and the fix agent then resolved it: a "finding", not a plain "success".
        notice = Notice(
            kind="finding",
            body=_fallback_note(job) if end.fallback_model else None,
        )
    return run.end(
        state,
        reason,
        error=end.error,
        report=report_path if report_written else None,
        facts=facts,
        notice=notice,
    )
