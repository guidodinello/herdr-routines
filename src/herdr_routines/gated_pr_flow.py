"""The `kind: gated` PR-target flow: run the checks on each open PR, dispatch a fix worker
for a failing one and verify that worker's result.

Split out of `tick.py` (issue 060).
"""

from collections.abc import Callable
from datetime import datetime
from functools import partial
from pathlib import Path
from typing import Literal

from logger import get_logger

from herdr_routines import verify
from herdr_routines.agent_run import AgentTask, NewTab
from herdr_routines.auto_fix import (
    EligiblePR,
    attempt_count_for_pr,
    build_fix_prompt,
    build_worker_agent_name,
    fetch_failing_checks,
    fetch_fix_worker_threads,
    is_eligible,
    killed_last_worker,
    launch_queue,
    list_open_prs,
    quota_queue,
    reported_spent,
)
from herdr_routines.config import (
    DEFAULT_TRUSTED_REVIEW_AUTHORS,
    Job,
    VerifyGate,
)
from herdr_routines.dispatch_common import (
    Occurrence,
    _append_running,
    _fallback_note,
    _pr_worker_is_live,
    _prepare_worktree,
    _quota_verdict,
    _run_fix_worker,
    _VerifyWorker,
    _with_trigger,
    _WorkerFailed,
    _WorkerResult,
    _WorkerSettled,
    launch_limit_error,
    launch_limit_note,
    quota_note,
)
from herdr_routines.endings import (
    EndState,
    Notice,
    PrRef,
    Run,
    already_told_of_edits,
)
from herdr_routines.gates import remote_owner_and_repo
from herdr_routines.github import (
    GhClient,
    GitHubError,
    PullRequest,
    RealGhClient,
    TrustedAuthors,
)
from herdr_routines.herdr import (
    AgentStatus,
    HerdrClient,
)
from herdr_routines.history import (
    PERSON_TRIGGERS,
    HistoryExtra,
    default_reports_dir,
)
from herdr_routines.pipeline_state import branch_in_flight
from herdr_routines.reasons import Reason, ReasonText, failed_to_launch
from herdr_routines.repos import (
    CheckoutBusy,
    ensure_repo,
)
from herdr_routines.verify import VerifyContext, VerifyTarget

log = get_logger(__name__)


def _process_pr_target(
    job: Job,
    history_path: Path,
    *,
    client: HerdrClient,
    now: datetime,
    occurrence: Occurrence,
    trusted_review_authors: tuple[str, ...] = DEFAULT_TRUSTED_REVIEW_AUTHORS,
) -> tuple[str, bool]:
    """PR-target gate: enumerate eligible PRs, dispatch fix workers per flagged PR.

    Only PRs and review threads from trusted authors (``trusted_review_authors`` plus
    the authenticated gh user, `TrustedAuthors.of`) are considered, so no other
    account's text can make a PR eligible or reach a fix worker's prompt."""
    run = Run(job, history_path, client, now, occurrence)
    run_id = occurrence.run_id
    gh = RealGhClient()

    # Ensure repo checkout before any git remote / worktree operations
    try:
        ensure_repo(job)
    except CheckoutBusy:
        # Contention, not a failed run (issue 079): let the dispatch turn it into a
        # `skipped`/`checkout_busy` record under the occurrence's trigger.
        raise
    except (RuntimeError, OSError) as e:
        reason: Reason = (
            "clone_failed" if not (job.repo / ".git").exists() else "repo_sync_failed"
        )
        return run.end("failed", reason, error=str(e))

    try:
        owner, repo_name = remote_owner_and_repo(job.repo)
    except Exception as e:  # noqa: BLE001
        return run.end("failed", "repo_detection_failed", error=str(e))

    try:
        author = gh.api_user()
    except Exception as e:  # noqa: BLE001
        return run.end("failed", "gh_auth_missing", error=str(e))

    trusted = TrustedAuthors.of(trusted_review_authors, viewer_login=author)
    try:
        open_prs = list_open_prs(
            gh,
            owner=owner,
            repo=repo_name,
            branch_prefix="auto/",
            trusted_authors=trusted,
        )
    except GitHubError as e:
        return run.end("failed", "pr_list_failed", error=str(e))

    eligible: list[EligiblePR] = []
    for pr_info in open_prs:
        # A fix worker would share the branch with the pipeline run still working on it.
        if branch_in_flight(pr_info.head_ref):
            log.info("%s: PR #%d left to its pipeline run", job.name, pr_info.number)
            continue
        elig = is_eligible(
            gh, owner=owner, repo=repo_name, pr=pr_info, trusted_authors=trusted
        )
        if elig is not None:
            eligible.append(elig)

    eligible.sort(key=lambda e: e.pr.number)
    # PRs out of attempts are reported once and take no worker slot.
    reported = reported_spent(history_path, job.name, field="pr_number")
    unspent: list[tuple[EligiblePR, int]] = []
    looked_at: list[EligiblePR] = []
    spent_count = 0
    for elig_pr in eligible:
        attempt = attempt_count_for_pr(history_path, job.name, elig_pr.pr.number)
        if attempt < job.max_attempts_per_target:
            unspent.append((elig_pr, attempt))
            continue
        looked_at.append(elig_pr)
        spent_count += 1
        if elig_pr.pr.number in reported:
            continue
        # No later run looks at the tree of a spent PR, so this one names what a killed
        # last worker left there.
        left = _untold_edits_of_killed_worker(job, history_path, elig_pr.pr.number)
        run.progress(
            PrRef(elig_pr.pr.number),
            "skipped",
            "max_attempts_exceeded",
            facts=HistoryExtra(attempt=attempt, target="pr"),
            edits_left_in=left,
            notice=Notice(
                headline=f"PR #{elig_pr.pr.number} skipped",
                body=None
                if left is None
                else f"max_attempts_exceeded; {_edits_note(left)}",
            ),
        )

    on_demand = occurrence.extra.get("trigger") in PERSON_TRIGGERS
    # A launch that started no agent costs no attempt, so it has a limit of its own.
    launches = launch_queue(
        history_path,
        job.name,
        {item[0].pr.number: item for item in unspent},
        field="pr_number",
        now=now,
        on_demand=on_demand,
    )
    for (elig_pr, attempt), failed_launches in launches.stopped:
        looked_at.append(elig_pr)
        if failed_launches.told:
            continue
        run.progress(
            PrRef(elig_pr.pr.number),
            "skipped",
            "launch_limit_reached",
            error=launch_limit_error(failed_launches),
            facts=HistoryExtra(attempt=attempt, target="pr"),
            notice=Notice(
                headline=f"PR #{elig_pr.pr.number} given up",
                body=launch_limit_note(job, failed_launches),
            ),
        )
    looked_at.extend(elig_pr for elig_pr, _ in launches.waiting)

    # A walled PR goes to the back, so a false match cannot hold back the others, and so
    # does one whose launch failed. One that keeps hitting the wall is tried once a day, and
    # takes no slot until then.
    unspent, waiting = quota_queue(
        history_path,
        job.name,
        launches.ready,
        field="pr_number",
        now=now,
        on_demand=on_demand,
        first=launches.first,
    )
    looked_at.extend(elig_pr for elig_pr, _ in waiting)

    failed_count = 0
    dispatched_count = 0
    used_fallback = False
    skipped_over_cap = 0
    # PRs left unvisited once a worker hit the model's quota wall.
    held_back = 0
    # The PR and marker of the quota wall that ended the dispatching.
    wall: str | None = None
    # The PR and reason of the last launch that started no agent, and whether any did.
    launch_failure: str | None = None
    agent_started = False
    # Skips that are neither the cap, the attempt budget nor the wall (issue 070): a PR
    # whose head could not be read, or whose worktree a human has to clean.
    skipped_other = 0
    # (PR number, worktree path, reason) of every dirty worktree left for a human.
    dirty_worktrees: list[tuple[int, str, str]] = []
    # The cap counts workers started, not PRs looked at.
    for position, (elig_pr, attempt) in enumerate(unspent):
        if wall is not None:
            held_back = len(unspent) - position
            break
        if dispatched_count >= job.max_workers_per_tick:
            skipped_over_cap = len(unspent) - position
            break
        looked_at.append(elig_pr)

        if _pr_worker_is_live(client, job.name, elig_pr.pr.number):
            continue

        # No head to measure the worker's push against: an agent run we could not verify
        # would burn an attempt on an infrastructure gap, so do not start one (issue 070).
        if elig_pr.pr.head_sha is None:
            log.warning(
                "%s: PR #%d skipped, head commit unknown",
                job.name,
                elig_pr.pr.number,
            )
            run.progress(
                PrRef(elig_pr.pr.number),
                "skipped",
                "pr_head_unknown",
                facts=HistoryExtra(attempt=attempt, target="pr"),
            )
            skipped_other += 1
            continue

        failing_checks = fetch_failing_checks(
            gh, owner=owner, repo=repo_name, number=elig_pr.pr.number
        )
        thread_bodies, given_thread_ids = fetch_fix_worker_threads(
            gh,
            owner=owner,
            repo=repo_name,
            number=elig_pr.pr.number,
            trusted_authors=trusted,
        )

        verify_worker = partial(
            _verify_fix_worker,
            job,
            gh=gh,
            run_id=run_id,
            now=now,
            owner=owner,
            repo=repo_name,
            pr=elig_pr.pr,
            given_thread_ids=given_thread_ids,
            trusted=trusted,
        )
        starting = partial(
            _append_worker_running,
            job,
            history_path,
            occurrence,
            elig_pr.pr.number,
            now=now,
        )
        worker_outcome = _dispatch_fix_worker(
            job=job,
            pr=elig_pr.pr,
            reason=elig_pr.reason,
            run_id=run_id,
            attempt=attempt,
            owner=owner,
            repo=repo_name,
            client=client,
            failing_checks=failing_checks,
            thread_bodies=thread_bodies,
            starting=starting,
            verify_worker=verify_worker,
        )

        # A refusal that never launched an agent (issue 070) spent no attempt and is not
        # a failure of this tick: record it `skipped`, tell a human once, and leave the
        # tree exactly as it is.
        if (
            isinstance(worker_outcome, _WorkerFailed)
            and worker_outcome.reason == "worktree_reuse_not_clean"
            and worker_outcome.worktree_path is not None
        ):
            wt = worker_outcome.worktree_path
            notice = None
            if not already_told_of_edits(history_path, job.name, wt):
                notice = _blocked_notice(elig_pr.pr.number, wt)
            run.progress(
                PrRef(elig_pr.pr.number),
                "skipped",
                worker_outcome.reason,
                error=worker_outcome.error,
                facts=HistoryExtra(
                    headRefName=elig_pr.pr.head_ref,
                    attempt=attempt,
                    target="pr",
                    worktree_path=wt,
                ),
                edits_left_in=wt,
                notice=notice,
            )
            dirty_worktrees.append((elig_pr.pr.number, wt, worker_outcome.reason))
            skipped_other += 1
            continue

        agent_name = build_worker_agent_name(job.name, elig_pr.pr.number, run_id)
        outcome_state: Literal["done", "failed"] = "failed"
        outcome_reason: Reason | ReasonText | None = None
        outcome_error: str | None = None
        outcome_report_path: str | None = None
        outcome_agent_status: AgentStatus | None = None
        verify_results: tuple[verify.VerifyResult, ...] = ()
        if isinstance(worker_outcome, _WorkerSettled):
            outcome_state = worker_outcome.state
            outcome_reason = worker_outcome.reason
            outcome_report_path = worker_outcome.report_path
            outcome_agent_status = worker_outcome.final_agent_status
            if outcome_state == "done":
                # `done` is the agent's word (issue 070): prove the worktree is clean and
                # the PR changed before keeping it.
                verify_results = verify_worker(worker=worker_outcome)
                failed_gate = next((r for r in verify_results if not r.passed), None)
                if failed_gate is not None:
                    outcome_state = "failed"
                    outcome_reason = failed_gate.reason
            if (marker := _quota_verdict(worker_outcome, verify_results)) is not None:
                outcome_state = "failed"
                outcome_reason, outcome_error = "quota_exhausted", marker
        else:
            outcome_reason = worker_outcome.reason
            outcome_error = worker_outcome.error

        # A worker starts on a clean tree, so what it leaves is news whatever it ended
        # as. A killed one ran no gate to say so.
        left = None
        tree = worker_outcome.worktree_path
        if (
            outcome_state == "failed"
            and tree is not None
            and verify.has_uncommitted_changes(Path(tree))
        ):
            left = tree
            dirty_worktrees.append((elig_pr.pr.number, tree, str(outcome_reason)))

        extra_record = HistoryExtra(
            headRefName=elig_pr.pr.head_ref,
            attempt=attempt,
            eligible_reason=elig_pr.reason,
            fix_worker_agent=agent_name,
            pane_id=worker_outcome.pane_id,
            report_path=outcome_report_path,
            report_written=outcome_report_path is not None,
            final_agent_status=outcome_agent_status,
            target="pr",
        )
        if worker_outcome.fallback_model is not None:
            extra_record["fallback_model"] = worker_outcome.fallback_model
            used_fallback = True
        if outcome_reason is not None:
            extra_record["reason"] = outcome_reason
        if outcome_error is not None:
            extra_record["error"] = outcome_error
        if verify_results:
            extra_record["verify"] = [
                {"gate": r.gate, "passed": r.passed, "reason": r.reason}
                for r in verify_results
            ]
        if worker_outcome.worktree_path:
            extra_record["worktree_path"] = worker_outcome.worktree_path
        if outcome_state == "failed":
            log.warning(
                "%s: PR #%d dispatch failed: reason=%s error=%s",
                job.name,
                elig_pr.pr.number,
                outcome_reason,
                outcome_error,
            )

        run.progress(
            PrRef(elig_pr.pr.number),
            outcome_state,
            facts=extra_record,
            edits_left_in=left,
            # With the row: the row says the tree was told about, and the run may die
            # before it ends.
            notice=None if left is None else _blocked_notice(elig_pr.pr.number, left),
        )

        if outcome_state == "failed":
            failed_count += 1
        if outcome_reason == "quota_exhausted":
            wall = f"PR #{elig_pr.pr.number}: {outcome_error}"
        if failed_to_launch(outcome_state, outcome_reason):
            launch_failure = f"PR #{elig_pr.pr.number}: {outcome_reason}"
        else:
            agent_started = True
        dispatched_count += 1

    skipped_count = (
        spent_count
        + skipped_other
        + skipped_over_cap
        + held_back
        + len(waiting)
        + len(launches.waiting)
        + len(launches.stopped)
    )
    state: EndState = "failed" if failed_count else "done"

    report: Path | None = None
    try:
        reports_dir = default_reports_dir()
        reports_dir.mkdir(parents=True, exist_ok=True)
        report_path = reports_dir / f"{run_id}.md"
        report_lines = [
            f"# Gate tick report: {run_id}",
            "",
            f"- **Job**: {job.name}",
            f"- **Time**: {now.isoformat()}",
            "- **Target**: pr",
            f"- **Enumerated**: {len(open_prs)} open PRs",
            f"- **Eligible**: {len(eligible)}",
            f"- **Dispatched**: {dispatched_count}",
            f"- **Failed**: {failed_count}",
            f"- **Skipped (cap)**: {skipped_over_cap}",
            f"- **Skipped (attempts)**: {spent_count}",
            f"- **Held back (quota)**: {held_back}",
            f"- **Waiting a day (quota)**: {len(waiting)}",
            f"- **Waiting after a failed launch**: {len(launches.waiting)}",
            f"- **Stopped (launches)**: {len(launches.stopped)}",
            "",
        ]
        for elig_pr in sorted(looked_at, key=lambda e: e.pr.number):
            report_lines.append(f"- PR #{elig_pr.pr.number}: {elig_pr.reason}")
        if dirty_worktrees:
            report_lines += ["", "## Uncommitted changes kept for a human"]
            report_lines += [
                f"- PR #{number}: {wt_path} ({why}) — not discarded; rescue or "
                f"discard by hand"
                for number, wt_path, why in dirty_worktrees
            ]
        report_path.write_text("\n".join(report_lines) + "\n")
        report = report_path
    except Exception as e:  # noqa: BLE001
        log.warning("%s: could not write aggregate report: %s", job.name, e)

    summary = (
        f"{job.name}: {state} "
        f"(enumerated={len(open_prs)}, eligible={len(eligible)}, "
        f"dispatched={dispatched_count}, skipped={skipped_count}, "
        f"failed={failed_count})"
    )

    if failed_count:
        body = f"{dispatched_count} dispatched, {skipped_count} skipped"
        if wall is not None:
            body += f"; {wall}; {quota_note(now)}"
        if launch_failure is not None:
            body += f"; {launch_failure}, no agent started"
        # A wall is the run's only quota failure, since it ends the dispatching.
        walled_only = wall is not None and failed_count == 1
        notice = Notice(body=body, cause="quota_exhausted" if walled_only else None)
    else:
        # dispatched_count > 0 means the gate found eligible PRs and dispatched fix
        # workers for them — worth a "finding"-tier notification even though the job
        # itself didn't fail; a clean run with nothing eligible is "success"-tier
        # (on-failure's default silence is exactly the "nothing to report" case issue
        # 009 wants suppressed).
        notice = Notice(
            kind="finding" if dispatched_count > 0 else None,
            body=_fallback_note(job) if used_fallback else None,
        )
    # Told once a day while it lasts, so not when an agent started: that is news.
    launches_only = launch_failure is not None and not agent_started
    return run.end(
        state,
        "launch_failed" if launches_only else None,
        report=report,
        facts=HistoryExtra(
            gate="failed" if failed_count else "passed",
            target="pr",
            enumerated=len(open_prs),
            eligible=len(eligible),
            dispatched=dispatched_count,
            skipped=skipped_count,
            failed=failed_count,
        ),
        notice=notice,
        summary=summary,
    )


def _blocked_notice(number: int, tree: str) -> Notice:
    return Notice(
        headline=f"PR #{number} blocked",
        body=_edits_note(tree),
    )


def _edits_note(tree: str) -> str:
    return f"uncommitted changes in {tree}; rescue or discard by hand"


def _untold_edits_of_killed_worker(
    job: Job, history_path: Path, number: int
) -> str | None:
    """The tree in which the killed last worker of PR `number` left uncommitted changes
    that nobody was told of. None too when the tree is gone or git cannot read it."""
    killed = killed_last_worker(
        history_path, job.name, field="pr_number", target=number
    )
    tree = (killed.extra or {}).get("worktree_path") if killed is not None else None
    if (
        not isinstance(tree, str)
        or not verify.has_uncommitted_changes(Path(tree))
        or already_told_of_edits(history_path, job.name, tree)
    ):
        return None
    return tree


def _append_worker_running(
    job: Job,
    history_path: Path,
    occurrence: Occurrence,
    number: int,
    tree: str,
    *,
    now: datetime,
) -> None:
    """The row of a worker about to start on PR `number` (issue 128): it counts as an
    attempt until the worker's result takes its place (`auto_fix._attempt_rows`). It names
    the tree, so that edits a killed worker leaves there are news
    (`endings.already_told_of_edits`)."""
    about = HistoryExtra(pr_number=number, target="pr", worktree_path=tree)
    _append_running(
        job,
        history_path,
        Occurrence(occurrence.run_id, _with_trigger(occurrence, about)),
        now=now,
    )


def _dispatch_fix_worker(
    *,
    job: Job,
    pr: PullRequest,
    reason: str,
    run_id: str,
    attempt: int,
    owner: str,
    repo: str,
    client: HerdrClient,
    failing_checks: str,
    thread_bodies: str,
    starting: Callable[[str], None],
    verify_worker: _VerifyWorker | None = None,
) -> _WorkerResult:
    """Dispatch a single fix worker for a PR, in a worktree on the PR head branch itself
    (review finding B), not on build_branch_name's: that creates a new auto/* branch,
    which the agent would push to instead of the PR branch. `starting` is called once, with
    the worktree, right before the agent starts, and not at all when there is none."""
    from herdr_routines.runner import (
        substitute_prompt,
    )

    agent_name = build_worker_agent_name(job.name, pr.number, run_id)
    pr_run_id = f"{run_id}-pr{pr.number}"
    report_path = default_reports_dir() / f"auto-fix-{run_id}-pr{pr.number}.md"

    wt_path = _prepare_worktree(job, branch=pr.head_ref, name=f"autofix-pr{pr.number}")
    if isinstance(wt_path, _WorkerFailed):
        return wt_path

    try:
        # A run served again has the same run_id: a report here is an earlier pass's. The
        # last one is kept for a person to read, until `prune` deletes it by age.
        if report_path.exists():
            report_path.replace(report_path.with_suffix(".earlier.md"))
    except OSError as e:
        return _WorkerFailed(reason="report_dir_creation_failed", error=str(e))

    # Build prompt with real data (review finding C) and report path (review finding D)
    prompt_text = job.prompt or build_fix_prompt(
        pr_number=pr.number,
        branch=pr.head_ref,
        failing_checks=failing_checks,
        thread_bodies=thread_bodies,
        owner_repo=f"{owner}/{repo}",
        report_path=str(report_path),
    )
    prompt_text = substitute_prompt(
        prompt_text, report_path=report_path, job_name=job.name, run_id=pr_run_id
    )

    starting(str(wt_path))
    # Start agent in the worktree (review finding B)
    return _run_fix_worker(
        client,
        AgentTask(
            job=job,
            name=agent_name,
            place=NewTab(wt_path, agent_name),
            prompt=prompt_text,
            proof_path=report_path,
            tail_id=pr_run_id,
            timeout_ms=job.timeout_ms,
        ),
        wt_path=wt_path,
        verify_worker=verify_worker,
    )


# The post-settle gates a gated fix worker must pass to stay `done` (issue 070). Order is
# precedence: when both fail the dirty tree is the recorded reason, because it is what
# wedges every later attempt on the branch.
_FIX_WORKER_GATES: tuple[VerifyGate, ...] = ("worktree_clean", "pushed_or_replied")


def _verify_fix_worker(
    job: Job,
    *,
    gh: GhClient,
    run_id: str,
    now: datetime,
    owner: str,
    repo: str,
    pr: PullRequest,
    worker: _WorkerSettled,
    given_thread_ids: tuple[str, ...] | None,
    trusted: TrustedAuthors,
) -> tuple[verify.VerifyResult, ...]:
    """Run `_FIX_WORKER_GATES` for a fix worker whose agent settled. The agent's `done`
    is its word; these read the worktree and the PR."""
    return verify.run_verify_gates(
        _FIX_WORKER_GATES,
        VerifyContext(
            job=job,
            run_id=run_id,
            started_at=now,
            report_path=Path(worker.report_path or ""),
            gh=gh,
            trusted_review_authors=(),
            target=VerifyTarget(owner, repo, pr.number),
            trusted_authors=trusted,
            worktree_path=Path(worker.worktree_path) if worker.worktree_path else None,
            dispatch_head_sha=pr.head_sha,
            given_thread_ids=given_thread_ids,
        ),
    )
