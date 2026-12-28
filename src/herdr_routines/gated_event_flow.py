"""The `kind: gated` event-target flow: one polled GitHub event, its worker dispatch and
the verify gates on that worker's result.

Split out of `tick.py` (issue 060).
"""

import subprocess
from collections.abc import Collection, Mapping
from datetime import datetime
from functools import partial
from pathlib import Path
from typing import Final, Literal

from logger import get_logger

from herdr_routines import verify
from herdr_routines.agent_run import AgentTask, NewTab
from herdr_routines.auto_fix import (
    GithubEvent,
    attempt_count_for_event,
    build_event_fix_prompt,
    build_worker_agent_name,
    enrich_event_detail,
    event_title,
    event_worktree_slug,
    last_quota_walls,
    poll_github_event,
    trusted_openers,
)
from herdr_routines.config import (
    DEFAULT_TRUSTED_REVIEW_AUTHORS,
    GateCheck,
    Job,
    VerifyGate,
)
from herdr_routines.dispatch_common import (
    QUOTA_WAIT_REASON,
    Occurrence,
    _fallback_note,
    _find_existing_worktree,
    _is_valid_branch_name,
    _quota_verdict,
    _run_fix_worker,
    _VerifyWorker,
    _WorkerFailed,
    _WorkerResult,
    _WorkerSettled,
    _worktree_reuse_check,
    quota_note,
    quota_wait_summary,
    quota_wait_until,
)
from herdr_routines.endings import (
    EndState,
    EventRef,
    Notice,
    Run,
    edits_left_in,
    pass_over,
    poll_answered,
    poll_failed,
)
from herdr_routines.gated_pr_flow import (
    _FIX_WORKER_GATES,
)
from herdr_routines.gates import remote_owner_and_repo
from herdr_routines.github import GhClient, RealGhClient, repo_owner_and_name
from herdr_routines.herdr import (
    AgentStatus,
    HerdrClient,
)
from herdr_routines.history import (
    HistoryExtra,
    default_reports_dir,
    read_job,
)
from herdr_routines.reasons import Reason, ReasonText
from herdr_routines.repos import (
    CheckoutBusy,
    ensure_repo,
)
from herdr_routines.verify import VerifyContext, VerifyTarget

log = get_logger(__name__)


# What an event poll was read with. Every row with a watermark carries them.
_READ_FACTS: Final = ("query", "repo", "match", "trusted_authors")


def _poll_read(
    gh: GhClient,
    check: GateCheck,
    *,
    owner: str,
    repo: str,
    trusted_review_authors: tuple[str, ...],
) -> HistoryExtra:
    """The `_READ_FACTS` of a poll, spelled so that two equal reads compare equal.
    `match` is never None, which would read as a row from before issue 122, and keeps its
    letter case, as the poll compares it (`auto_fix._event_matches`)."""
    read = HistoryExtra(
        query=check.query, repo=f"{owner}/{repo}".casefold(), match=check.match or {}
    )
    trusted = trusted_openers(gh, check, trusted_review_authors)
    if trusted is not None:
        read["trusted_authors"] = trusted.logins
    return read


def _watermark_facts(
    read: HistoryExtra,
    check: GateCheck,
    events: list[GithubEvent],
    done: Collection[str],
) -> HistoryExtra:
    """The polled events that need nothing more (`done`), and how they were read. The only
    writer of `last_seen_event_ids`, so no row can forget the second part."""
    return read | HistoryExtra(
        target=_event_target(check),
        polled=len(events),
        last_seen_event_ids=[e.event_id for e in events if e.event_id in done],
    )


def _last_seen_event_ids(
    history_path: Path, job_name: str, read: HistoryExtra
) -> tuple[list[str] | None, bool]:
    """The event IDs already handled, and whether the row that says so names this `read`
    in full (True when there is no row).

    They are the `last_seen_event_ids` of the latest record that carries them (a failed
    poll carries none and leaves the watermark where it was). None means start afresh,
    which is not the same as an empty watermark: no poll has ever succeeded, or the latest
    one read something else. For `issues:opened` that is a change in any of `_READ_FACTS`.
    A PR query has no baseline, so afresh makes every PR that matches new: only another
    query or repository does that. A fact the row does not name counts as unchanged. The
    attempts of an event are counted apart, by an id that does not name the repository.

    The latest watermark, not a union over all history: an event that clears and
    comes back (CI red again on the same PR, a label removed and re-added) is absent
    from the poll in between, so it drops out of the watermark and fires again. Nor is an
    older one looked up when the latest was read another way: it misses what happened
    since."""
    now: Mapping[str, object] = read
    decisive = _READ_FACTS if now["query"] == "issues:opened" else ("query", "repo")
    for record in reversed(read_job(history_path, job_name)):
        row = record.extra or {}
        ids = row.get("last_seen_event_ids")
        if not isinstance(ids, list):
            continue
        on_record = all(row.get(fact) == now.get(fact) for fact in _READ_FACTS)
        if any(row.get(fact) not in (None, now.get(fact)) for fact in decisive):
            return None, on_record
        return [e for e in ids if isinstance(e, str)], on_record
    return None, True


def _poll_results(history_path: Path, job_name: str) -> list[datetime | None]:
    """The job's polls in order: when one failed, or None for one that answered. A poll
    that answered leaves a watermark; only the three poll exits write a `failed` row with
    a `gate` and none."""
    results: list[datetime | None] = []
    for record in read_job(history_path, job_name):
        extra = record.extra or {}
        if isinstance(extra.get("last_seen_event_ids"), list):
            results.append(None)
        elif record.state == "failed" and "gate" in extra:
            results.append(record.ts)
    return results


def _event_target(check: GateCheck) -> str:
    """The event's own kind for the history `target` field: an `issues:opened` poll
    fires on issues, every other query fires on PRs. Kept distinct from `job.target`
    (where a fix lands) so an issue event is never recorded as a PR."""
    return "issue" if check.query == "issues:opened" else "pr"


def _resolve_event_owner_repo(job: Job, check: GateCheck) -> tuple[str, str]:
    """owner/repo for the event poll: the check's explicit `repo:` when set, else the
    job's managed-clone `repository:` URL, else the job repo's `origin` remote. Raises
    on a missing/unparseable source so the caller can fail closed rather than silently
    poll the wrong repo."""
    if check.repo:
        owner, repo_name = check.repo.split("/", 1)
        return owner, repo_name
    if job.repository:
        return repo_owner_and_name(job.repository)
    try:
        return remote_owner_and_repo(job.repo)
    except RuntimeError as e:
        raise RuntimeError(
            "cannot resolve owner/repo for github_event check: set the check's "
            f"'repo:', the job's 'repository:', or an 'origin' git remote ({e})"
        ) from e


def _process_event_target(
    job: Job,
    history_path: Path,
    *,
    client: HerdrClient,
    now: datetime,
    occurrence: Occurrence,
    check: GateCheck,
    trusted_review_authors: tuple[str, ...] = DEFAULT_TRUSTED_REVIEW_AUTHORS,
    on_demand: bool = False,
) -> tuple[str, bool]:
    """Event-triggered gate (issue 014): poll `gh` for matching events, diff the IDs
    against `last_seen_event_ids`, and dispatch one worker per new event (capped by
    `max_workers_per_tick`). No new event → clean pass, no agent, no worktree; a
    poll failure fails closed as a gate error (never a silent green).

    The tick polls every few minutes, so its poll writes no row and sends nothing when it
    has nothing to say (`_must_be_recorded` has the exceptions), and an event it cannot
    start a worker for is reported once. A run somebody asked for (`on_demand`: `run` or
    `/job`) always does both: it has a `running` row to close and a person waiting for the
    answer.

    ``trusted_review_authors`` scopes an `issues:opened` poll without `match.author`
    to issues from trusted authors (`poll_github_event`)."""
    run = Run(job, history_path, client, now, occurrence)
    run_id = occurrence.run_id
    gh = RealGhClient()
    event_target = _event_target(check)
    polls = _poll_results(history_path, job.name)
    previous_poll_failed = bool(polls) and polls[-1] is not None

    def _gate_error(
        reason: Reason, error: Exception, facts: HistoryExtra
    ) -> tuple[str, bool]:
        """A poll that got no answer. The tick reports an outage once while it lasts,
        then daily."""
        if on_demand:
            return run.end("failed", reason, error=str(error), facts=facts)
        return poll_failed(
            job,
            history_path,
            client=client,
            now=now,
            reason=reason,
            error=str(error),
            polls=polls,
            facts=facts,
        )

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
        return _gate_error(reason, e, HistoryExtra(gate="failed", target=event_target))

    try:
        owner, repo_name = _resolve_event_owner_repo(job, check)
    except Exception as e:  # noqa: BLE001
        return _gate_error(
            "repo_detection_failed",
            e,
            HistoryExtra(gate="failed", target=event_target),
        )

    # Fail closed: an auth/rate-limit/transient `gh` failure is a gate ERROR, never
    # "no events" — the same rule every GitHub read follows (unverifiable != green).
    try:
        events = poll_github_event(
            gh,
            owner=owner,
            repo=repo_name,
            check=check,
            trusted_review_authors=trusted_review_authors,
        )
        read = _poll_read(
            gh,
            check,
            owner=owner,
            repo=repo_name,
            trusted_review_authors=trusted_review_authors,
        )
    except Exception as e:  # noqa: BLE001
        return _gate_error(
            "github_event_poll_failed",
            e,
            HistoryExtra(gate="failed", target=event_target, query=check.query),
        )

    last_seen, on_record = _last_seen_event_ids(history_path, job.name, read)
    if last_seen is None and check.query == "issues:opened":
        # First successful poll, or the first since the job reads something else: every
        # open issue would look new and get a fix worker. Adopt them as the baseline
        # instead, so only issues opened from now on fire.
        # prs:labels and ci:failed keep firing on the first poll; a labelled PR or a
        # red CI that already exists is usually exactly what the job is for.
        return run.end(
            "done",
            facts=_watermark_facts(read, check, events, {e.event_id for e in events})
            | HistoryExtra(gate="baseline"),
            notice=Notice(
                headline="baseline",
                body=f"baseline adopted ({len(events)} open issues)",
                kind="finding" if events else "success",
            ),
            summary=(f"{job.name}: done (baseline, {len(events)} open issues adopted)"),
        )

    seen = set(last_seen or [])
    new_events = [e for e in events if e.event_id not in seen]
    # The watermark is the polled events that need nothing more: already seen, or
    # handled this tick (worker done, or a branch name that is not valid). An over-cap
    # event or one whose worker failed stays out of it, so the next tick retries it until
    # the per-event budget taps out. An exhausted event stays out of it too.
    handled: set[str] = set()

    def _watermark() -> HistoryExtra:
        return _watermark_facts(read, check, events, seen | handled)

    def _must_be_recorded() -> bool:
        """Whether a poll that starts no worker still needs a row: to close a run somebody
        asked for, to let an event that cleared fire again, to end a poll outage, or to
        say how the watermark was read when the latest row does not."""
        changed = set(_watermark()["last_seen_event_ids"]) != set(last_seen or [])
        return on_demand or previous_poll_failed or changed or not on_record

    if not new_events:
        summary = f"{job.name}: done (no new events)"
        facts = _watermark() | HistoryExtra(gate="passed")
        if on_demand:
            return run.end("done", facts=facts, summary=summary)
        if _must_be_recorded():
            poll_answered(job, history_path, now=now, facts=facts)
        return summary, False

    dispatched_count = 0
    skipped_count = 0
    failed_count = 0
    used_fallback = False
    # The report of each worker started.
    reports: list[str | None] = []

    # A budget-exhausted event is reported once and spends no dispatch slot (issue 078):
    # unlike before, the first exhaustion is never added to the watermark, so it must not
    # starve the events behind it on later ticks.
    attempts = {
        e.event_id: attempt_count_for_event(history_path, job.name, e.event_id)
        for e in new_events
    }
    # One pass over the job's history for what was already reported about each event,
    # instead of re-scanning the whole file once per event (issue 078).
    exhausted_reported: set[str] = set()
    # Event id -> the tree its latest record said was left with uncommitted changes. A
    # worker that ran since started on a clean tree, so finding it dirty again is news.
    told_of_edits: dict[str, str | None] = {}
    for record in read_job(history_path, job.name):
        extra = record.extra
        event_id = extra.get("event_id") if extra else None
        if extra is None or not isinstance(event_id, str):
            continue
        if extra.get("reason") == "max_attempts_exceeded":
            exhausted_reported.add(event_id)
        told_of_edits[event_id] = edits_left_in(record)
    candidates: list[GithubEvent] = []
    for event in new_events:
        attempt = attempts[event.event_id]
        if attempt >= job.max_attempts_per_target:
            # The budget tapped out (issue 078): the event stays out of the `handled`
            # watermark — a gated failure is never written off as seen — and is retried
            # no further because every later tick lands here. Report the exhaustion
            # once; repeating the same record and notification every tick would only
            # bury the first one.
            if on_demand or event.event_id not in exhausted_reported:
                run.progress(
                    EventRef(event.event_id, event.number),
                    "skipped",
                    "max_attempts_exceeded",
                    facts=HistoryExtra(attempt=attempt, target=event_target),
                    notice=Notice(body=f"max_attempts_exceeded for {event.event_id}"),
                )
                exhausted_reported.add(event.event_id)
            skipped_count += 1
            continue
        candidates.append(event)

    # A walled event goes to the back, so a false match cannot hold back the others.
    walls = last_quota_walls(history_path, job.name, field="event_id", now=now)
    candidates.sort(key=lambda event: walls[event.event_id])

    # The wait keeps the tick from hammering a walled model. Somebody asking for a run is a
    # reason to try it again.
    wait_until = (
        None if on_demand else quota_wait_until(history_path, job.name, now=now)
    )
    if wait_until is not None and candidates:
        # Start nothing, and leave the events unhandled so they fire after the wait.
        if _must_be_recorded():
            pass_over(
                job,
                history_path,
                client=client,
                now=now,
                state="skipped",
                reason=QUOTA_WAIT_REASON,
                run_id=run_id,
                facts=_watermark() | HistoryExtra(new=len(new_events)),
            )
        return quota_wait_summary(job.name, wait_until), False

    skipped_over_cap = 0
    # The event and marker of the quota wall that ended the dispatching.
    wall: str | None = None

    # The cap counts workers started: an event refused before one starts takes no slot.
    for position, event in enumerate(candidates):
        if wall is not None:
            skipped_count += len(candidates) - position
            break
        if dispatched_count >= job.max_workers_per_tick:
            skipped_over_cap = len(candidates) - position
            break
        attempt = attempts[event.event_id]
        about = EventRef(event.event_id, event.number)
        detailed = enrich_event_detail(gh, event, owner=owner, repo=repo_name)
        # The head ref is GitHub data that becomes a `git worktree add` argument and a
        # worktree lookup key, so it must be a well-formed branch name first. Checked
        # after enrichment, which may replace it. A malformed name stays malformed, so
        # the event is skipped and marked seen rather than retried every tick; a check
        # that could not run is a failed attempt, retried within the event's budget.
        head_ref = detailed.head_ref
        ref_ok = _is_valid_branch_name(head_ref) if head_ref else True
        if ref_ok is None:
            run.progress(
                about,
                "failed",
                "head_ref_check_failed",
                facts=HistoryExtra(attempt=attempt, target=event_target),
            )
            failed_count += 1
            continue
        # head_ref is necessarily truthy when ref_ok is False; the extra check exists
        # only to narrow the Optional for mypy.
        if not ref_ok and head_ref:
            run.progress(
                about,
                "skipped",
                "invalid_head_ref",
                facts=HistoryExtra(head_ref=head_ref, target=event_target),
                notice=Notice(body=f"invalid_head_ref for {event.event_id}"),
            )
            skipped_count += 1
            handled.add(event.event_id)
            continue

        agent_name = build_worker_agent_name(job.name, event.number, run_id)
        verify_worker = partial(
            _verify_event_worker,
            job,
            gh=gh,
            run_id=run_id,
            now=now,
            owner=owner,
            repo=repo_name,
            query=check.query,
            event=detailed,
            trusted_review_authors=trusted_review_authors,
        )
        worker_outcome = _dispatch_event_worker(
            job=job,
            event=detailed,
            run_id=run_id,
            owner=owner,
            repo=repo_name,
            client=client,
            gh=gh,
            match_author=(check.match or {}).get("author"),
            trusted_review_authors=trusted_review_authors,
            verify_worker=verify_worker,
        )

        # Same refusal rule as the pr path (issue 070): no agent ran, so it is a `skipped`
        # that spends no attempt and leaves the event unseen to be re-checked next poll.
        if (
            isinstance(worker_outcome, _WorkerFailed)
            and worker_outcome.reason == "worktree_reuse_not_clean"
            and worker_outcome.worktree_path is not None
        ):
            wt = worker_outcome.worktree_path
            if on_demand or told_of_edits.get(event.event_id) != wt:
                run.progress(
                    about,
                    "skipped",
                    worker_outcome.reason,
                    error=worker_outcome.error,
                    facts=HistoryExtra(
                        attempt=attempt, target=event_target, worktree_path=wt
                    ),
                    edits_left_in=wt,
                    notice=_blocked_notice(event.event_id, wt),
                )
            skipped_count += 1
            continue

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
                # `done` is the agent's word (issue 078, mirroring 070's PR path): prove
                # the query's required action happened before keeping it.
                verify_results = verify_worker(worker=worker_outcome)
                failed_gate = next((r for r in verify_results if not r.passed), None)
                if failed_gate is not None:
                    outcome_state = "failed"
                    outcome_reason = failed_gate.reason
            if (marker := _quota_verdict(worker_outcome, verify_results)) is not None:
                outcome_state = "failed"
                outcome_reason, outcome_error = "quota_exhausted", marker
        else:
            # Keep the worker's own reason (issue 078): the PR path already does
            # (tick.py:_process_pr_target) instead of the old hardcoded `gate_failed`.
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

        extra_record = HistoryExtra(
            attempt=attempt,
            fix_worker_agent=agent_name,
            pane_id=worker_outcome.pane_id,
            report_path=outcome_report_path,
            report_written=outcome_report_path is not None,
            final_agent_status=outcome_agent_status,
            target=event_target,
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
                "%s: event %s dispatch failed: reason=%s error=%s",
                job.name,
                event.event_id,
                outcome_reason,
                outcome_error,
            )

        run.progress(
            about,
            outcome_state,
            facts=extra_record,
            edits_left_in=left,
            notice=None if left is None else _blocked_notice(event.event_id, left),
        )
        reports.append(outcome_report_path)

        if outcome_state == "failed":
            failed_count += 1
        else:
            handled.add(event.event_id)
        if outcome_reason == "quota_exhausted":
            wall = f"event {event.event_id}: {outcome_error}"
        dispatched_count += 1

    state: EndState = "failed" if failed_count else "done"
    summary = (
        f"{job.name}: {state} "
        f"(polled={len(events)}, new={len(new_events)}, "
        f"dispatched={dispatched_count}, skipped={skipped_count})"
    )
    facts = _watermark() | HistoryExtra(
        gate="failed" if failed_count else "passed",
        new=len(new_events),
        dispatched=dispatched_count,
        skipped=skipped_count,
        skipped_over_cap=skipped_over_cap,
    )
    if not (dispatched_count or failed_count or on_demand):
        if _must_be_recorded():
            poll_answered(job, history_path, now=now, facts=facts)
        return summary, False

    if failed_count:
        body = f"{dispatched_count} dispatched, {skipped_count} skipped"
        if wall is not None:
            body += f"; {wall}; {quota_note(now)}"
        # A wall is the run's only quota failure, since it ends the dispatching.
        walled_only = wall is not None and failed_count == 1
        notice = Notice(body=body, cause="quota_exhausted" if walled_only else None)
    else:
        notice = Notice(
            kind="finding" if dispatched_count else None,
            body=_fallback_note(job) if used_fallback else None,
        )
    # One event's report speaks for the run; with several, each row names its own.
    only_report = reports[0] if len(reports) == 1 else None
    return run.end(
        state,
        report=None if only_report is None else Path(only_report),
        facts=facts,
        notice=notice,
        summary=summary,
    )


def _blocked_notice(event_id: str, tree: str) -> Notice:
    return Notice(
        headline=f"event {event_id} blocked",
        body=f"uncommitted changes in {tree}; rescue or discard by hand",
    )


def _dispatch_event_worker(
    *,
    job: Job,
    event: GithubEvent,
    run_id: str,
    owner: str,
    repo: str,
    client: HerdrClient,
    gh: GhClient,
    match_author: str | None,
    trusted_review_authors: tuple[str, ...],
    verify_worker: _VerifyWorker | None = None,
) -> _WorkerResult:
    """Dispatch one fix worker for a new GitHub event. Mirrors `_dispatch_fix_worker`
    but seeds `build_event_fix_prompt` from the event payload instead of PR CI/threads.
    The worker checks out the event's head branch when the event carries one (a PR
    event), else a detached base checkout."""
    from herdr_routines.runner import (
        substitute_prompt,
    )

    agent_name = build_worker_agent_name(job.name, event.number, run_id)
    event_run_id = f"{run_id}-evt{event.number}"
    report_path = default_reports_dir() / f"auto-event-{run_id}-{event.number}.md"

    try:
        ensure_repo(job)
    except CheckoutBusy:
        # Contention, not a failed run (issue 079): let the dispatch turn it into a
        # `skipped`/`checkout_busy` record under the occurrence's trigger.
        raise
    except (RuntimeError, OSError) as e:
        return _WorkerFailed(
            reason=(
                "clone_failed"
                if not (job.repo / ".git").exists()
                else "repo_sync_failed"
            ),
            error=str(e),
        )

    try:
        report_path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        return _WorkerFailed(reason="report_dir_creation_failed", error=str(e))

    prompt_text = job.prompt or build_event_fix_prompt(
        job_name=job.name,
        event=event,
        owner_repo=f"{owner}/{repo}",
        report_path=str(report_path),
        base=job.base,
        title=event_title(
            gh,
            event,
            match_author=match_author,
            trusted_review_authors=trusted_review_authors,
        ),
    )
    prompt_text = substitute_prompt(
        prompt_text, report_path=report_path, job_name=job.name, run_id=event_run_id
    )

    # A PR event's head branch may already be checked out elsewhere (the
    # orchestrator retains its worktree, or babysit's fix worker holds it); git
    # refuses a second `worktree add` on it, so reuse that checkout instead, exactly
    # like _dispatch_fix_worker (issue 036).
    existing_wt = (
        _find_existing_worktree(job.repo, event.head_ref) if event.head_ref else None
    )
    if existing_wt is not None:
        ok, detail = _worktree_reuse_check(existing_wt)
        if not ok:
            return _WorkerFailed(
                reason="worktree_reuse_not_clean",
                error=f"existing worktree {existing_wt} for {event.head_ref}: {detail}",
                worktree_path=str(existing_wt),
            )
        wt_path = existing_wt
    else:
        wt_path = (
            Path(job.repo)
            / ".worktrees"
            / f"event-{event_worktree_slug(event.event_id)}"
        )
        try:
            subprocess.run(
                [
                    "git",
                    "-C",
                    str(job.repo),
                    "worktree",
                    "remove",
                    "--force",
                    str(wt_path),
                ],
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            target_ref = event.head_ref or job.base
            if event.head_ref:
                proc = subprocess.run(
                    [
                        "git",
                        "-C",
                        str(job.repo),
                        "worktree",
                        "add",
                        "--",
                        str(wt_path),
                        target_ref,
                    ],
                    capture_output=True,
                    text=True,
                    timeout=30,
                    check=False,
                )
            else:
                proc = subprocess.run(
                    [
                        "git",
                        "-C",
                        str(job.repo),
                        "worktree",
                        "add",
                        "--detach",
                        "--",
                        str(wt_path),
                        target_ref,
                    ],
                    capture_output=True,
                    text=True,
                    timeout=30,
                    check=False,
                )
            if proc.returncode != 0:
                raise RuntimeError(f"git worktree add failed: {proc.stderr.strip()}")
        except Exception as e:  # noqa: BLE001
            return _WorkerFailed(reason="worktree_creation_failed", error=str(e))

    return _run_fix_worker(
        client,
        AgentTask(
            job=job,
            name=agent_name,
            place=NewTab(wt_path, agent_name),
            prompt=prompt_text,
            proof_path=report_path,
            tail_id=event_run_id,
            timeout_ms=job.timeout_ms,
        ),
        wt_path=wt_path,
        verify_worker=verify_worker,
        dispatch_head_sha=event.head_sha,
    )


# What proves an event worker's `done` per `github_event` query (issue 078). A PR-shaped
# event uses 070's gate set; an issue has no head branch, so the work shipping means a
# comment on it or a PR linked to it. The config loader's query set is closed, so a
# missing key is a programming error, not a query we can safely guess a gate set for:
# `_verify_event_worker` raises rather than silently applying another query's gates.
_EVENT_WORKER_GATES: dict[str, tuple[VerifyGate, ...]] = {
    "prs:labels": _FIX_WORKER_GATES,
    "ci:failed": _FIX_WORKER_GATES,
    "issues:opened": ("worktree_clean", "commented_or_linked"),
}


def _verify_event_worker(
    job: Job,
    *,
    gh: GhClient,
    run_id: str,
    now: datetime,
    owner: str,
    repo: str,
    query: str | None,
    event: GithubEvent,
    worker: _WorkerSettled,
    trusted_review_authors: tuple[str, ...],
) -> tuple[verify.VerifyResult, ...]:
    """Run the query's settle gates for an event worker whose agent said `done`. The
    agent's word is not proof: these read the worktree and the PR/issue (issue 078)."""
    if query is None or query not in _EVENT_WORKER_GATES:
        raise ValueError(
            f"{job.name}: no settle gates defined for github_event query {query!r}"
        )
    gates = _EVENT_WORKER_GATES[query]
    return verify.run_verify_gates(
        gates,
        VerifyContext(
            job=job,
            run_id=run_id,
            started_at=now,
            report_path=Path(worker.report_path or ""),
            gh=gh,
            trusted_review_authors=trusted_review_authors,
            target=VerifyTarget(owner, repo, event.number),
            worktree_path=Path(worker.worktree_path) if worker.worktree_path else None,
            dispatch_head_sha=worker.dispatch_head_sha,
            given_thread_ids=None,
        ),
    )
