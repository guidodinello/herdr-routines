"""The systemd entrypoint: load config, decide which jobs are due under the brief global tick
lock, run each under its own job dispatch lock (issue 079), write history. This is what `herdr-routines tick` calls. See docs/plan-v1.md §3/§4.
"""

import fcntl
import os
from collections.abc import Callable, Collection, Generator, Iterable
from contextlib import AbstractContextManager, ExitStack, contextmanager, nullcontext
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Final, Literal

from logger import get_logger

from herdr_routines.audit_flow import (
    _audit_cycle,
    _live_audit_agent_exists,
)
from herdr_routines.auto_fix import poll_github_event
from herdr_routines.config import (
    DEFAULT_TRUSTED_REVIEW_AUTHORS,
    Job,
    RoutinesConfig,
)
from herdr_routines.dispatch_common import (
    QUOTA_WAIT_REASON,
    Occurrence,
    _append_running,
    _live_agent_exists,
    _occurrence_extra,
    _reap_agents_of_rebooted_run,
    quota_wait_until,
)
from herdr_routines.endings import (
    Notice,
    Run,
    end_unexpected,
    pass_over,
    poll_answered,
    poll_failed,
)
from herdr_routines.gated_base_flow import (
    _process_base_target,
)
from herdr_routines.gated_event_flow import (
    _event_target,
    _last_seen_event_ids,
    _poll_read,
    _process_event_target,
    _resolve_event_owner_repo,
    _watermark_facts,
)
from herdr_routines.gated_pr_flow import (
    _process_pr_target,
)
from herdr_routines.github import RealGhClient
from herdr_routines.herdr import (
    HerdrClient,
)
from herdr_routines.history import (
    PERSON_TRIGGERS,
    TERMINAL_STATES,
    TRIGGER_CRON,
    TRIGGER_EVENT,
    HistoryExtra,
    HistoryRecord,
    append,
    maybe_rotate,
    read_job,
)
from herdr_routines.pipeline_flow import (
    _bare_pipeline_run_id,
    _classify_pipeline_outcome,
    _launch_pipeline_run,
    _pipeline_run_is_live,
    _pipeline_stage_independence_issue,
    _waiting_for_watchdog_after_reboot,
    pipeline_report_path,
)
from herdr_routines.pipeline_watchdog import (
    system_boot_epoch,
)
from herdr_routines.reasons import Reason, rule
from herdr_routines.repos import (
    CheckoutBusy,
    checkout_lock,
    ensure_repo,
    is_repo_less,
)
from herdr_routines.retry import (
    RETRY_DROPPED_REASON,
    dispatched_occurrence,
    pending_retry,
    retry_decision,
    retry_occurrence,
    schedule_record,
)
from herdr_routines.routine_flow import (
    _run_routine,
)
from herdr_routines.runner import (
    make_run_id,
)
from herdr_routines.schedule import (
    Decision,
    Due,
    NotDue,
    NotScheduled,
    ScheduleResult,
    decide,
    event_trigger_for,
    is_stale,
    open_run,
)
from herdr_routines.tmp_hygiene import reap_tmp

log = get_logger(__name__)


def default_lock_path() -> Path:
    plugin_dir = os.environ.get("HERDR_PLUGIN_STATE_DIR")
    base = (
        Path(plugin_dir)
        if plugin_dir
        else Path.home() / ".local" / "state" / "herdr-routines"
    )
    return base / "tick.lock"


@contextmanager
def tick_lock(path: Path) -> Generator[bool]:
    """Exclusive, non-blocking flock. Yields True if acquired, False if another tick already
    holds it — callers should exit quietly (rc 0) rather than treat that as an error, since it
    just means the previous tick is still running (docs/plan-v1.md §4)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_RDWR)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def job_lock_path(history_path: Path, job_name: str) -> Path:
    """The per-job dispatch lock (issue 079): a sibling of the history file's state dir,
    so it follows the same `HERDR_PLUGIN_STATE_DIR` override the history path does."""
    return history_path.parent / "locks" / f"job-{job_name}.lock"


@contextmanager
def job_lock(history_path: Path, job_name: str) -> Generator[bool]:
    """Exclusive, non-blocking flock held for one job's *entire* synchronous dispatch.

    Replaces the tick-wide lock that used to span a run (issue 079): a long run of job A
    holds only `locks/job-A.lock`, so ticks and manual runs of job B proceed. Yields True
    when acquired and False when another dispatcher of the same job already holds it —
    the loser records `skipped` with reason `dispatch_in_flight` rather than racing the
    `rt-<job>` agent name or mutating the shared checkout."""
    path = job_lock_path(history_path, job_name)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_RDWR)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


@contextmanager
def hold_job_locks(
    history_path: Path, job_names: Iterable[str]
) -> Generator[list[str]]:
    """Try every named job's dispatch lock, non-blocking, and hold the ones won.

    Yields the names whose lock another process holds (a dispatch in flight). An empty
    list means this caller now holds every lock, so no routine, gated, audit, manual or
    request dispatch can be running or start until the block exits. Self-update uses this
    to keep issue 053's "never swap code under a running dispatch" guarantee now that a
    dispatch no longer holds the global tick lock (issue 079)."""
    busy: list[str] = []
    with ExitStack() as stack:
        for name in sorted(set(job_names)):
            if not stack.enter_context(job_lock(history_path, name)):
                busy.append(name)
        yield busy


@dataclass(frozen=True, slots=True)
class TickOutcome:
    """What one `run_tick` call did. `any_job_failed` is what `cli._cmd_tick` maps to a
    non-zero process exit — it is True only when a job this tick *itself* called `execute_run`
    for and got back a state other than "done" (`failed`, or `interrupted_unknown` from an
    unsettled agent status). It is never set for a routine scheduling outcome
    (`missed`/`skipped`/`not due`), so systemd only marks the unit "failed" for a genuine
    operational problem, not a job that simply wasn't due.

    Note the one case that also writes `interrupted_unknown` but does *not* set this flag: the
    stale-running recovery path in `_guard_open_run` (a *previous* tick's crashed run, open
    past `schedule.is_stale`). That record describes a past tick's failure, not this one's own
    execution — this tick didn't run anything for it, so it has nothing of its own to report as
    failed. That past tick, whenever it ran, already exited non-zero on its own account (or was
    killed outright, which systemd/monitoring sees independently)."""

    summaries: tuple[str, ...]
    any_job_failed: bool


def run_tick(
    config: RoutinesConfig, history_path: Path, *, client: HerdrClient, now: datetime
) -> TickOutcome:
    """Process every enabled job once. Does not raise for individual job failures; each is
    captured in its own history record so one bad job cannot prevent the rest from being
    evaluated."""
    # /tmp hygiene preamble (issue 027): best-effort reap under tick.lock, never fails
    # the tick. Runs before this tick's dispatches so leaked agent .so files and pytest
    # artifacts are cleaned before its new agent spawns. The lock does not exclude live
    # agents: other dispatches hold only their job locks (issue 079), so the reap's age
    # check (newest mtime in a tree) is what keeps a live run's files. Configured from `defaults:` only.
    tmp_hygiene = config.tmp_hygiene
    if tmp_hygiene.enabled:
        with tick_lock(default_lock_path()) as acquired:
            if not acquired:
                log.info(
                    "tmp hygiene: skipped, tick lock %s is held", default_lock_path()
                )
            else:
                try:
                    reaped = reap_tmp(
                        tmp_dir=Path(tmp_hygiene.tmp_dir),
                        max_age_s=tmp_hygiene.max_age_s,
                    )
                    log.info(
                        "tmp hygiene: removed %d, skipped %d fresh, %d errors",
                        reaped.removed,
                        reaped.skipped_fresh,
                        reaped.errors,
                    )
                except Exception as e:  # noqa: BLE001
                    log.warning("tmp hygiene reap failed (continuing): %s", e)

    summaries: list[str] = []
    any_job_failed = False
    for job in config.jobs:
        try:
            # A disabled pipeline job can still have a run to close: `herdr-routines
            # run` starts one, and the tick sends its only message.
            if not job.enabled and not (
                job.kind == "pipeline"
                and open_run(read_job(history_path, job.name)) is not None
            ):
                continue
            summary, failed = _process_job(
                job,
                history_path,
                client=client,
                now=now,
                trusted_review_authors=config.trusted_review_authors,
            )
        except Exception as e:
            # One job's unexpected error must not skip the rest of the tick.
            log.exception("%s: unexpected error (continuing)", job.name)
            summary = end_unexpected(
                job,
                history_path,
                client=client,
                now=now,
                error=e,
                occurrence=None,
                holds_job_lock=False,
            )
            failed = True
        summaries.append(summary)
        any_job_failed = any_job_failed or failed

    # History rotation (issue 021), after dispatch rather than before it: the records that
    # pushed the file past the threshold are the ones this tick just wrote, and rotating
    # first would always be a tick behind. `maybe_rotate` is a rename and never a delete, so
    # it is safe to run unattended here; it carries the same best-effort contract as the reap
    # above, because a state-dir housekeeping failure must not be the reason systemd marks
    # the unit failed and a job never dispatches. Deleting anything is `prune`'s job.
    with tick_lock(default_lock_path()) as acquired:
        if not acquired:
            # Never wait on the global lock here: a tick decision phase holds it briefly,
            # but skip-and-warn keeps the end of a tick from stalling behind another one
            # (issue 079's documented lock ordering).
            log.warning(
                "history rotation skipped: tick lock %s is held", default_lock_path()
            )
        else:
            try:
                maybe_rotate(
                    history_path,
                    max_bytes=config.retention.history_max_bytes,
                    max_age_days=config.retention.history_max_age_days,
                    # Rotation names the roll after the clock at rotation time, not tick
                    # start: a tick that ran for an hour must not sort its roll before a
                    # shorter tick that started later (issue 079).
                    now=datetime.now(UTC),
                )
            except Exception as e:  # noqa: BLE001
                log.warning("history rotation failed (continuing): %s", e)

    return TickOutcome(summaries=tuple(summaries), any_job_failed=any_job_failed)


def _skip_on_tick_lock(job: Job) -> tuple[str, bool]:
    """A decision phase that lost the global lock exits quietly, as a whole tick used to.
    The holder is another tick's decision phase (seconds, or an event job's `ensure_repo`
    and `gh` poll), housekeeping, or self-update; never a long run (issue 079)."""
    log.info("%s: skipped, tick lock %s is held", job.name, default_lock_path())
    return f"{job.name}: skipped (tick lock held)", False


def _guard_open_run(
    job: Job,
    history_path: Path,
    *,
    client: HerdrClient,
    now: datetime,
    records: list[HistoryRecord],
) -> tuple[str, bool] | None:
    """The open-run guards every non-pipeline decision phase runs before its triggers.

    A stale `running` record is reconciled to `interrupted_unknown`, but only while this
    tick holds the job's dispatch lock (issue 079). A held lock proves the run is alive,
    since flock dies with its process: a job dispatched late in a sequential tick looks
    older than it is, so the record alone cannot tell. The lock is probed only when a
    record looks stale, so a probe rarely meets a real dispatcher.

    A run still in flight (lock held, or a fresh `running` record) skips without writing
    anything, as before issue 079: a record here would be trigger-less, so it would count
    as a scheduled terminal and consume the cron occurrence the run does not serve (issue
    074), once per tick for the whole run."""
    run = open_run(records)
    if run is None:
        return None
    in_flight = f"{job.name}: skipped (already running)", False
    if not is_stale(job, run, now=now):
        return in_flight
    with job_lock(history_path, job.name) as idle:
        if not idle:
            return in_flight
        # Read again under the lock: the run may have ended since `records` were read.
        run = open_run(read_job(history_path, job.name))
        if run is None:
            return None
        if not is_stale(job, run, now=now):
            return in_flight
        stale_extra = HistoryExtra()
        reaped = _reap_agents_of_rebooted_run(
            client, job, run, boot_epoch=system_boot_epoch()
        )
        if reaped:
            stale_extra["reaped_agents"] = reaped
        occurrence = (
            Occurrence("", HistoryExtra())
            if run.run_id is None
            else dispatched_occurrence(read_job(history_path, job.name), run.run_id)
        )
        Run(job, history_path, client, now, occurrence).end(
            "interrupted_unknown", "stale_running_record", facts=stale_extra
        )
    return None


def _skip_if_agent_live(
    job: Job,
    history_path: Path,
    *,
    client: HerdrClient,
    now: datetime,
    live_check: Callable[[HerdrClient, Job], bool],
) -> tuple[str, bool] | None:
    """The `agent_name_live` guard, run before the schedule decision so a live agent is
    reported as a skip even when the occurrence is not due. It runs after
    `_guard_open_run`, so it only fires for an agent that outlived its run's record, as
    before issue 079. The check is repeated inside the job-locked dispatch."""
    if not live_check(client, job):
        return None
    pass_over(
        job,
        history_path,
        client=client,
        now=now,
        state="skipped",
        reason="agent_name_live",
    )
    return f"{job.name}: skipped (agent already live)", False


def _process_audit_job(
    job: Job, history_path: Path, *, client: HerdrClient, now: datetime
) -> tuple[str, bool]:
    """Decide a kind: audit job under the brief global lock, then dispatch under its
    per-job lock (issues 057, 058, 079).

    The schedule guards are a gated job's; when the cron fires, `_audit_cycle` runs the
    audit, diffs its findings against the ledger, and dispatches at most one fix worker."""
    with tick_lock(default_lock_path()) as acquired:
        if not acquired:
            return _skip_on_tick_lock(job)
        pending = _decide_audit_job(job, history_path, client=client, now=now)
    return _finish_dispatch(pending, client=client)


def _decide_audit_job(
    job: Job, history_path: Path, *, client: HerdrClient, now: datetime
) -> tuple[str, bool] | _PendingDispatch:
    records = read_job(history_path, job.name)
    if not records:
        append(
            history_path, HistoryRecord.new(ts=now, job=job.name, state="registered")
        )
        return f"{job.name}: registered", False

    open_run_skip = _guard_open_run(
        job, history_path, client=client, now=now, records=records
    )
    if open_run_skip is not None:
        return open_run_skip

    live_skip = _skip_if_agent_live(
        job,
        history_path,
        client=client,
        now=now,
        live_check=_live_audit_agent_exists,
    )
    if live_skip is not None:
        return live_skip

    return _fire_triggers(
        job,
        history_path,
        client=client,
        now=now,
        live_check=_live_audit_agent_exists,
    )


def _process_gated_job(
    job: Job,
    history_path: Path,
    *,
    client: HerdrClient,
    now: datetime,
    trusted_review_authors: tuple[str, ...] = DEFAULT_TRUSTED_REVIEW_AUTHORS,
) -> tuple[str, bool]:
    """Decide a gated job under the brief global lock, then dispatch its checks/fix
    worker under the per-job lock (issues 049, 079)."""
    with tick_lock(default_lock_path()) as acquired:
        if not acquired:
            return _skip_on_tick_lock(job)
        pending = _decide_gated_job(
            job,
            history_path,
            client=client,
            now=now,
            trusted_review_authors=trusted_review_authors,
        )
    return _finish_dispatch(pending, client=client)


def _decide_gated_job(
    job: Job,
    history_path: Path,
    *,
    client: HerdrClient,
    now: datetime,
    trusted_review_authors: tuple[str, ...] = DEFAULT_TRUSTED_REVIEW_AUTHORS,
) -> tuple[str, bool] | _PendingDispatch:
    # Standard guards (same as _process_job for regular jobs).
    records = read_job(history_path, job.name)
    if not records:
        append(
            history_path, HistoryRecord.new(ts=now, job=job.name, state="registered")
        )
        return f"{job.name}: registered", False

    open_run_skip = _guard_open_run(
        job, history_path, client=client, now=now, records=records
    )
    if open_run_skip is not None:
        return open_run_skip

    live_skip = _skip_if_agent_live(
        job,
        history_path,
        client=client,
        now=now,
        live_check=_live_agent_exists,
    )
    if live_skip is not None:
        return live_skip

    return _fire_triggers(
        job,
        history_path,
        client=client,
        now=now,
        trusted_review_authors=trusted_review_authors,
        live_check=_live_agent_exists,
    )


def _fire_triggers(
    job: Job,
    history_path: Path,
    *,
    client: HerdrClient,
    now: datetime,
    trusted_review_authors: tuple[str, ...] = DEFAULT_TRUSTED_REVIEW_AUTHORS,
    live_check: Callable[[HerdrClient, Job], bool] | None = None,
) -> tuple[str, bool] | _PendingDispatch:
    """What the job's triggers decide this tick (issue 075), after the guards (registered,
    stale) every kind shares.

    Returns a `_PendingDispatch` when an occurrence is due: the caller has been running
    under the brief global decision lock and now releases it before the per-job dispatch
    lock is taken (issue 079).

    The cron trigger goes first: a due occurrence dispatches and the event poll waits for
    the next tick, so one tick starts at most one run per job. A cron that is not due, or
    missed, falls through to the event trigger. A job with neither fires nothing and writes
    nothing: a request-only job is never reported missed.

    A gated job whose `github_event` check *is* its gate (issue 077) takes the event path
    every tick: its cron no longer has a gate to evaluate, and the moved check keeps
    014's poll-and-fire behaviour."""
    if live_check is None:
        live_check = _live_agent_exists
    event_trigger, event_is_gate = event_trigger_for(job)
    # Read after the guards, so an `interrupted_unknown` they just wrote counts.
    records = read_job(history_path, job.name)
    due = decide(job, records, now=now)
    if not event_is_gate:
        retry = _retry_pending_dispatch(
            job,
            history_path,
            records,
            due,
            client=client,
            now=now,
            trusted_review_authors=trusted_review_authors,
            live_check=live_check,
        )
        if retry is not None:
            return retry
    cron_summary: str | None = None
    if isinstance(due, NotDue):
        cron_summary = f"{job.name}: not due"
    elif isinstance(due, Due):
        if due.decision == Decision.RUN:
            run_id = make_run_id(job.name, due.occurrence)
            # Only a job that has already finished a scheduled run has a real "since" to
            # collapse against. A never-run job's registration is a scheduler watermark,
            # not missed work, so its first run does not invent a `missed` record.
            before_dispatch: tuple[_BeforeDispatch, ...] = ()
            if due.skipped_occurrences and due.counted_from is not None:
                collapsed = partial(
                    pass_over,
                    job,
                    history_path,
                    client=client,
                    state="missed",
                    reason="collapsed_earlier_occurrences",
                    facts=HistoryExtra(
                        skipped_occurrences=due.skipped_occurrences,
                        skipped_first=due.skipped_first.isoformat()
                        if due.skipped_first
                        else None,
                        skipped_last=due.skipped_last.isoformat()
                        if due.skipped_last
                        else None,
                    ),
                )
                before_dispatch = (lambda at: collapsed(now=at),)
            return _pending_occurrence(
                job,
                history_path,
                Occurrence(
                    run_id,
                    HistoryExtra(
                        trigger=TRIGGER_CRON,
                        scheduled_for=due.occurrence.isoformat(),
                        late_seconds=due.late_seconds,
                    ),
                ),
                client=client,
                trusted_review_authors=trusted_review_authors,
                live_check=live_check,
                before_dispatch=before_dispatch,
            )

        else:
            extra = HistoryExtra(occurrence=due.occurrence.isoformat())
            if due.skipped_occurrences:
                extra["skipped_occurrences"] = due.skipped_occurrences
            pass_over(
                job,
                history_path,
                client=client,
                now=now,
                state="missed",
                reason="outside_catch_up_window",
                facts=extra,
            )
            cron_summary = f"{job.name}: missed"

    if event_trigger is None:
        return cron_summary or f"{job.name}: not due (request only)", False

    event_result = _poll_event_trigger(
        job,
        history_path,
        client=client,
        now=now,
        trusted_review_authors=trusted_review_authors,
        live_check=live_check,
    )
    if isinstance(event_result, _PendingDispatch):
        if cron_summary is not None:
            return replace(event_result, prefix=cron_summary)
        return event_result
    event_summary, failed = event_result
    if cron_summary is not None:
        return f"{cron_summary}; {event_summary}", failed
    return event_summary, failed


# `phase` on the records `_poll_event_trigger` writes, so a poll's own history (watermark,
# failures) is told apart from the runs it started, which carry the same `trigger: event`.
_EVENT_POLL_PHASE = "event_poll"


def _event_poll_results(history_path: Path, job_name: str) -> list[datetime | None]:
    """The job's `trigger.event` polls in order: when one failed, or None for one that
    did not."""
    return [
        r.ts if r.state == "failed" else None
        for r in read_job(history_path, job_name)
        if r.extra and r.extra.get("phase") == _EVENT_POLL_PHASE
    ]


def _poll_event_trigger(
    job: Job,
    history_path: Path,
    *,
    client: HerdrClient,
    now: datetime,
    trusted_review_authors: tuple[str, ...],
    live_check: Callable[[HerdrClient, Job], bool],
) -> tuple[str, bool] | _PendingDispatch:
    """The `trigger.event` poll (issue 075): run the job once for the first new matching
    event, through the same `dispatch_occurrence` a cron firing uses.

    Dedupe is issue 014's: the polled event ids minus `_last_seen_event_ids`, the latest
    watermark, so an event that clears and comes back fires again. At most one event fires
    per tick (the rest stay out of the watermark and fire on later ticks), which keeps a
    tick's worst case at one run per job, as `validate`'s timeout budget assumes.

    The firing watermark is written once the dispatch has won the job lock and passed its
    guards, but *before* the run starts (issue 079): a skipped dispatch leaves the event to
    fire later, and a crash mid-run never re-fires it. The poll itself (`ensure_repo` and
    `gh`) runs in the decision phase under the global tick lock, so that lock is held for
    the poll's network round trips too, not only for the schedule decision. A failed run is retried by its own `retry_on` / `fallback_model`, not here.
    Every record this writes without a run_id carries `trigger: event`, so none of them
    counts toward `schedule.decide`. A poll failure fails closed (never "no events") and
    pages once while the outage lasts, then daily.

    A gated job whose `github_event` check was moved here (issue 077) keeps 014's whole
    poll path instead: per-event attempt budget, baseline adoption, head-ref validation
    and its `gate=passed/failed` record shapes. It is the same `_process_event_target`
    014 ran on the cron; `_gated_cycle` calls it too, for a run somebody asked for."""
    event_trigger, event_is_gate = event_trigger_for(job)
    if event_is_gate:
        if event_trigger is None:
            raise RuntimeError(f"{job.name}: no event trigger configured")
        occurrence = Occurrence(
            make_run_id(job.name, now), HistoryExtra(trigger=TRIGGER_EVENT)
        )
        return _PendingDispatch(
            job=job,
            history_path=history_path,
            live_check=live_check,
            dispatch=lambda dispatched_at: _process_event_target(
                job,
                history_path,
                client=client,
                now=dispatched_at,
                occurrence=occurrence,
                check=event_trigger,
                trusted_review_authors=trusted_review_authors,
            ),
            occurrence=occurrence,
        )

    check = job.trigger_event
    if check is None:
        raise RuntimeError(f"{job.name}: no event trigger configured")
    event_target = _event_target(check)
    polls = _event_poll_results(history_path, job.name)
    previously_failed = bool(polls) and polls[-1] is not None

    def _poll_failed(reason: Reason, error: str) -> tuple[str, bool]:
        return poll_failed(
            job,
            history_path,
            client=client,
            now=now,
            reason=reason,
            error=error,
            polls=polls,
            facts=HistoryExtra(
                trigger=TRIGGER_EVENT,
                phase=_EVENT_POLL_PHASE,
                target=event_target,
                query=check.query,
            ),
        )

    # The poll runs under the global tick lock, so it never waits for the checkout: one
    # non-blocking try, held across the sync (`ensure_repo` re-enters it). A holder is
    # another job's dispatch (issue 079), e.g. a `workspace: root` run working in the
    # tree. That is not an outage: skip quietly, leave the watermark alone so no event is
    # lost, and poll again next tick.
    with checkout_lock(job.repo) as checkout_free:
        if not checkout_free:
            log.info("%s: event poll skipped, checkout %s busy", job.name, job.repo)
            return f"{job.name}: not due (checkout busy)", False
        try:
            ensure_repo(job)
        except (RuntimeError, OSError) as e:
            sync_error: Exception | None = e
        else:
            sync_error = None
    if sync_error is not None:
        return _poll_failed(
            "clone_failed" if not (job.repo / ".git").exists() else "repo_sync_failed",
            str(sync_error),
        )
    try:
        owner, repo_name = _resolve_event_owner_repo(job, check)
    except Exception as e:  # noqa: BLE001
        return _poll_failed("repo_detection_failed", str(e))
    try:
        gh = RealGhClient()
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
        return _poll_failed("github_event_poll_failed", str(e))

    last_seen, on_record = _last_seen_event_ids(history_path, job.name, read)

    def _poll_facts(
        done: Collection[str], reason: Reason, *, new: int, dispatched: int
    ) -> HistoryExtra:
        return _watermark_facts(read, check, events, done) | HistoryExtra(
            trigger=TRIGGER_EVENT,
            phase=_EVENT_POLL_PHASE,
            reason=reason,
            new=new,
            dispatched=dispatched,
        )

    def _poll_answered(facts: HistoryExtra, *, at: datetime = now) -> None:
        poll_answered(job, history_path, now=at, facts=facts)

    if last_seen is None and check.query == "issues:opened":
        # Same first-poll rule as 014's gate: adopt the open issues as the baseline.
        _poll_answered(
            _poll_facts(
                {e.event_id for e in events}, "event_baseline", new=0, dispatched=0
            )
        )
        return f"{job.name}: baseline ({len(events)} open issues adopted)", False

    seen = set(last_seen or [])
    new_events = [e for e in events if e.event_id not in seen]
    fired = new_events[:1]
    facts = _poll_facts(
        seen | {e.event_id for e in fired},
        "event_poll",
        new=len(new_events),
        dispatched=len(fired),
    )

    # A quiet poll writes nothing, so a */5 tick adds no history line; a changed watermark,
    # the first poll after a failed one (which ends the outage) or a latest row that does
    # not say how it was read does.
    if not fired:
        changed = facts["last_seen_event_ids"] != (last_seen or [])
        if changed or previously_failed or not on_record:
            _poll_answered(facts)
        return f"{job.name}: not due (no new events)", False

    # A firing poll's watermark lands only once the dispatch has won the job lock and
    # passed its guards (issue 079): a skipped dispatch must leave the event unseen, so a
    # later poll fires it. It still lands before the run starts, so a crash mid-run never
    # re-fires it.
    event = fired[0]
    return _pending_occurrence(
        job,
        history_path,
        Occurrence(
            make_run_id(job.name, now),
            HistoryExtra(
                trigger=TRIGGER_EVENT,
                event_id=event.event_id,
                event_number=event.number,
            ),
        ),
        client=client,
        trusted_review_authors=trusted_review_authors,
        live_check=live_check,
        before_dispatch=(lambda at: _poll_answered(facts, at=at),),
    )


# Why a dispatch that was decided did not start (issue 079). Each writes a `skipped`
# record stamped with the occurrence's trigger, except a scheduled `already_running`: its
# record would use up the occurrence. A manual or request run maps any of them to a refusal
# (rc 1, plus a notification for `request`), never to a quiet success.
DispatchRefusal = Literal[
    "dispatch_in_flight",
    "already_running",
    "agent_name_live",
    "checkout_busy",
    "quota_wait",
]

_SCHEDULABLE_TRIGGERS: Final = frozenset({TRIGGER_CRON, TRIGGER_EVENT})


def _maybe_schedule_retry(job: Job, history_path: Path, occ: Occurrence) -> None:
    """Write the marker for the next attempt if `occ` failed with a retryable reason.

    The retry number comes from the occurrence, not from the failed record: only a routine
    records it there, and on a gated record `attempt` counts fix attempts on a PR."""
    if job.retry_attempts <= 0 or job.retry_on is None:
        return
    trigger = occ.extra.get("trigger")
    if not isinstance(trigger, str) or trigger not in _SCHEDULABLE_TRIGGERS:
        return
    records = read_job(history_path, job.name)
    # A `running` record on top means the run is still open (a pipeline launch), so an
    # earlier failure is not this occurrence's.
    failed = next(
        (
            r
            for r in reversed(records)
            if r.run_id is not None
            and (r.state == "running" or r.state in TERMINAL_STATES)
        ),
        None,
    )
    if failed is None or failed.state != "failed":
        return
    reason = (failed.extra or {}).get("reason")
    attempt = occ.extra.get("attempt", 0)
    if (
        not isinstance(reason, str)
        or reason not in job.retry_on
        or attempt >= job.retry_attempts
        or pending_retry(records) is not None
    ):
        return
    append(history_path, schedule_record(job, failed, attempt + 1, occurrence=occ))


def _retry_pending_dispatch(
    job: Job,
    history_path: Path,
    records: list[HistoryRecord],
    due: ScheduleResult,
    *,
    client: HerdrClient,
    now: datetime,
    trusted_review_authors: tuple[str, ...],
    live_check: Callable[[HerdrClient, Job], bool],
) -> tuple[str, bool] | _PendingDispatch | None:
    """What the job's pending retry decides, or None to go on with `due`. Every caller has
    run its live-agent guard first: that skip consumes the cron occurrence, which would
    otherwise look owed and drop the retry."""
    if job.retry_attempts <= 0:
        return None
    pending = pending_retry(records)
    if pending is None:
        return None
    decision = retry_decision(pending, due, now=now)
    if decision == "wait":
        return f"{job.name}: retry pending", False
    if decision == "drop":
        pass_over(
            job,
            history_path,
            client=client,
            now=now,
            state="skipped",
            reason=RETRY_DROPPED_REASON,
            trigger=pending.trigger,
            facts=HistoryExtra(attempt=pending.attempt, retry_of=pending.run_id),
        )
        return None
    occ = retry_occurrence(job, pending, now=now)
    return _pending_occurrence(
        job,
        history_path,
        occ,
        client=client,
        trusted_review_authors=trusted_review_authors,
        live_check=live_check,
    )


_BeforeDispatch = Callable[[datetime], None]


@dataclass(frozen=True, slots=True)
class _PendingDispatch:
    """A firing whose schedule decision ran under the brief global tick lock, now waiting
    to be dispatched under its per-job lock (issue 079). The callable is either the shared
    `dispatch_occurrence` or the gated event-target cycle, which never routed through it."""

    job: Job
    history_path: Path
    live_check: Callable[[HerdrClient, Job], bool]
    # Takes the dispatch-time clock, captured under the job lock (issue 079): a sequential
    # tick can reach this job long after its decision, so tick-start `now` is not its time.
    dispatch: Callable[[datetime], tuple[str, bool]]
    # What a skip or a raise is recorded under: its run_id, so a sync that finds the
    # checkout busy can close the `running` record it already wrote, and its trigger, so a
    # refused manual run is off-schedule and never consumes a cron occurrence. The poll of
    # a gated event job has only those two.
    occurrence: Occurrence
    prefix: str | None = None
    # Rows that belong to this firing but may land only once it really dispatches: the
    # collapsed earlier occurrences and a firing event poll's watermark. A skip must leave
    # the occurrence (and the event) owed, not recorded as handled. Each takes the
    # dispatch-time clock.
    before_dispatch: tuple[_BeforeDispatch, ...] = ()

    @property
    def trigger(self) -> str:
        return self.occurrence.extra.get("trigger") or TRIGGER_CRON


@dataclass(frozen=True, slots=True)
class DispatchOutcome:
    summary: str
    failed: bool
    refusal: DispatchRefusal | None = None


def _pending_occurrence(
    job: Job,
    history_path: Path,
    occ: Occurrence,
    *,
    client: HerdrClient,
    trusted_review_authors: tuple[str, ...],
    live_check: Callable[[HerdrClient, Job], bool],
    before_dispatch: tuple[_BeforeDispatch, ...] = (),
) -> _PendingDispatch:
    return _PendingDispatch(
        job=job,
        history_path=history_path,
        live_check=live_check,
        dispatch=lambda dispatched_at: dispatch_occurrence(
            job,
            history_path,
            occ,
            client=client,
            now=dispatched_at,
            trusted_review_authors=trusted_review_authors,
        ),
        occurrence=occ,
        before_dispatch=before_dispatch,
    )


def _root_checkout_lock(job: Job) -> AbstractContextManager[bool]:
    """The checkout lock a `workspace: root` dispatch holds for its whole run (issue 079):
    its agent works *in* the checkout, so no other job may fetch, fast-forward or run
    there meanwhile. Non-blocking, since a tick dispatches its jobs one after another and
    waiting here would stall every later job behind an hour-long run. Worktree-mode jobs
    only lock the checkout around their brief sync, inside `repos._ensure_checkout`."""
    if job.workspace != "root" or job.kind == "pipeline" or is_repo_less(job):
        return nullcontext(True)
    return checkout_lock(job.repo)


def _deferral_skip_recorded(
    history_path: Path, job_name: str, trigger: str, reason: str
) -> bool:
    """Whether this trigger already has a `reason` skip since the job last really ran
    (issues 079, 105). A contended checkout and a quota wait leave the occurrence owed, so
    every tick until they end would otherwise write its own `skipped` record."""
    for record in reversed(read_job(history_path, job_name)):
        extra = record.extra or {}
        if record.state == "running":
            return False
        if record.state in TERMINAL_STATES:
            if rule(extra.get("reason")).owed != "occurrence":
                return False
            if extra.get("reason") == reason and extra.get("trigger") == trigger:
                return True
    return False


def _dispatch_pending(
    pending: _PendingDispatch, *, client: HerdrClient
) -> DispatchOutcome:
    """Take the per-job lock and dispatch one decided firing (issue 079), and record one
    that raises.

    Losing the non-blocking lock is skip-not-queue: the loser records `skipped`
    (`dispatch_in_flight`) so a starved firing is visible in history, but that reason never
    consumes a cron occurrence (`reasons.rule`): the winner's terminal record
    does.

    The tick and `run` / `/job` both come through here, the one place that knows the
    occurrence's `run_id` and trigger, so a run that raises ends the same way from
    either (`run_tick` catches what raises before a dispatch). It is recorded while the
    lock is held, which proves the run left open is this one."""
    # Capture the clock at dispatch time, not at tick start (issue 079): a sequential tick
    # can reach this job long after its decision, and overlapping ticks may dispatch jobs
    # in a different order than they started, so every record this dispatch writes (and
    # the rotation after the tick) must use the clock as of now.
    now = datetime.now(UTC)

    def raised(error: Exception, *, holds_job_lock: bool) -> DispatchOutcome:
        log.error("%s: unexpected error", pending.job.name, exc_info=error)
        summary = end_unexpected(
            pending.job,
            pending.history_path,
            client=client,
            now=now,
            error=error,
            occurrence=pending.occurrence,
            holds_job_lock=holds_job_lock,
        )
        return DispatchOutcome(summary, True)

    try:
        with job_lock(pending.history_path, pending.job.name) as acquired:
            if not acquired:
                return _skip_dispatch(
                    pending,
                    now,
                    "dispatch_in_flight",
                    "skipped (dispatch in flight)",
                    client=client,
                )
            try:
                return _dispatch_locked(pending, client=client, now=now)
            except Exception as e:  # noqa: BLE001 — recorded, as `run_tick` does
                return raised(e, holds_job_lock=True)
    except Exception as e:  # noqa: BLE001 — recorded, as `run_tick` does
        # Raised while the lock was being taken or released, so without it.
        return raised(e, holds_job_lock=False)


def _skip_dispatch(
    pending: _PendingDispatch,
    now: datetime,
    reason: DispatchRefusal,
    summary: str,
    *,
    client: HerdrClient,
    run_id: str | None = None,
) -> DispatchOutcome:
    """Record why a decided firing did not start."""
    job = pending.job
    history_path = pending.history_path
    # A root-held checkout or a quota wait writes no `running` record, so suppress repeats
    # of the same trigger's skip; a sync that failed after `running` must still close that
    # record.
    if (
        run_id is None
        and reason in ("checkout_busy", "quota_wait")
        and _deferral_skip_recorded(history_path, job.name, pending.trigger, reason)
    ):
        log.info("%s: %s (already recorded)", job.name, summary)
        return DispatchOutcome(f"{job.name}: {summary}", False, refusal=reason)
    pass_over(
        job,
        history_path,
        client=client,
        now=now,
        state="skipped",
        reason=reason,
        trigger=pending.trigger,
        run_id=run_id,
    )
    return DispatchOutcome(f"{job.name}: {summary}", False, refusal=reason)


def _dispatch_locked(
    pending: _PendingDispatch, *, client: HerdrClient, now: datetime
) -> DispatchOutcome:
    """Dispatch one decided firing, with its job lock held. The live-agent guard, and for
    scheduled firings the open-run guard, are repeated here because the decision ran before
    the lock was won."""
    job = pending.job
    history_path = pending.history_path
    person = pending.trigger in PERSON_TRIGGERS
    skip = partial(_skip_dispatch, pending, now, client=client)

    # Read again under the lock: the decision's records may be out of date.
    run = open_run(read_job(history_path, job.name))
    if (
        not person
        and job.kind != "pipeline"
        and run is not None
        and not is_stale(job, run, now=now)
    ):
        return DispatchOutcome(
            f"{job.name}: skipped (already running)",
            False,
            refusal="already_running",
        )

    # A manual or request run of a pipeline must be refused, not launched alongside an
    # open run (and not silently reported as a failure): the pipeline branch of
    # `dispatch_occurrence` cannot express a refusal, so guard here.
    if job.kind == "pipeline" and person and run is not None:
        return skip("already_running", "skipped (already running)")

    if pending.live_check(client, job):
        return skip("agent_name_live", "skipped (agent already live)")

    # A scheduled gated run waits out a model quota wall (issue 105). A job whose event
    # check is its gate must keep polling, so `_process_event_target` waits for it.
    if not person and job.kind == "gated" and not event_trigger_for(job)[1]:
        until = quota_wait_until(history_path, job.name, now=now)
        if until is not None:
            return skip(
                QUOTA_WAIT_REASON,
                f"skipped ({QUOTA_WAIT_REASON} until {until.isoformat()})",
            )

    with _root_checkout_lock(job) as owned:
        if not owned:
            return skip("checkout_busy", "skipped (checkout busy)")
        for write in pending.before_dispatch:
            write(now)
        try:
            summary, failed = pending.dispatch(now)
        except CheckoutBusy as e:
            # The sync met another dispatch's checkout holder (issue 079). That is
            # contention, not a failed run: close any `running` record the dispatch
            # wrote (a pipeline launch writes none) and leave the occurrence owed.
            log.info("%s: dispatch skipped: %s", job.name, e)
            return skip(
                "checkout_busy",
                "skipped (checkout busy)",
                run_id=None if job.kind == "pipeline" else pending.occurrence.run_id,
            )
    if pending.prefix is not None:
        summary = f"{pending.prefix}; {summary}"
    return DispatchOutcome(summary, failed)


def _finish_dispatch(
    pending: tuple[str, bool] | _PendingDispatch,
    *,
    client: HerdrClient,
) -> tuple[str, bool]:
    if not isinstance(pending, _PendingDispatch):
        return pending
    outcome = _dispatch_pending(pending, client=client)
    return outcome.summary, outcome.failed


def dispatch_manual_occurrence(
    job: Job,
    history_path: Path,
    occ: Occurrence,
    *,
    client: HerdrClient,
    now: datetime,
    trusted_review_authors: tuple[str, ...] = DEFAULT_TRUSTED_REVIEW_AUTHORS,
) -> DispatchOutcome:
    """Dispatch a manual or request occurrence under the job lock (issues 074, 079).

    A non-None `refusal` means nothing was dispatched; `run` maps it to rc 1 and, for a
    request, a notification. It is the same lock-and-reverify path the tick's
    `_dispatch_pending` uses, so the two entry points cannot drift."""
    live_check = _live_audit_agent_exists if job.kind == "audit" else _live_agent_exists
    return _dispatch_pending(
        _pending_occurrence(
            job,
            history_path,
            occ,
            client=client,
            trusted_review_authors=trusted_review_authors,
            live_check=live_check,
        ),
        client=client,
    )


def dispatch_occurrence(
    job: Job,
    history_path: Path,
    occ: Occurrence,
    *,
    client: HerdrClient,
    now: datetime,
    trusted_review_authors: tuple[str, ...] = DEFAULT_TRUSTED_REVIEW_AUTHORS,
) -> tuple[str, bool]:
    """Everything after "this job is due" for one occurrence, per kind (issue 074). The tick
    reaches it from each `_process_*_job` once `schedule.decide` says RUN; `herdr-routines
    run` skips that decision and calls it directly. One function, so the two cannot drift."""
    if job.kind == "pipeline":
        # An off-schedule run of a pipeline with an open run is refused by
        # `_dispatch_pending` (an `already_running` refusal); this entry point only ever
        # launches a firing the job-locked dispatch already cleared.
        summary, failed = _launch_pipeline_run(
            job,
            history_path,
            client=client,
            now=now,
            run_id=occ.run_id,
            bare_run_id=_bare_pipeline_run_id(job.name, occ.run_id),
            running_extra=_occurrence_extra(occ),
        )
    elif job.kind == "audit":
        _append_running(job, history_path, occ, now=now)
        summary, failed = _audit_cycle(
            job, history_path, client=client, now=now, occurrence=occ
        )
    elif job.kind == "gated":
        summary, failed = _gated_cycle(
            job,
            history_path,
            occ,
            client=client,
            now=now,
            trusted_review_authors=trusted_review_authors,
        )
    else:
        summary, failed = _run_routine(
            job,
            history_path,
            occ,
            client=client,
            now=now,
            trusted_review_authors=trusted_review_authors,
        )
    _maybe_schedule_retry(job, history_path, occ)
    return summary, failed


def _gated_cycle(
    job: Job,
    history_path: Path,
    occ: Occurrence,
    *,
    client: HerdrClient,
    now: datetime,
    trusted_review_authors: tuple[str, ...],
) -> tuple[str, bool]:
    """One occurrence of a gated job, after the schedule guards: record `running`, then
    route to the pr / base target. The tick and `run` both land here (issue 074), except
    for a job gated on a `github_event` check: that check is its trigger (issue 077), so
    the tick polls it in `_poll_event_trigger` and only `run` and `/job` get here."""
    job.require_checks()
    target = job.require_target()
    event_check, event_is_gate = event_trigger_for(job)

    _append_running(job, history_path, occ, now=now)

    if event_is_gate and event_check is not None:
        return _process_event_target(
            job,
            history_path,
            client=client,
            now=now,
            occurrence=occ,
            check=event_check,
            trusted_review_authors=trusted_review_authors,
            on_demand=True,
        )
    if target == "pr":
        return _process_pr_target(
            job,
            history_path,
            client=client,
            now=now,
            occurrence=occ,
            trusted_review_authors=trusted_review_authors,
        )
    else:
        return _process_base_target(
            job, history_path, client=client, now=now, occurrence=occ
        )


def _process_job(
    job: Job,
    history_path: Path,
    *,
    client: HerdrClient,
    now: datetime,
    trusted_review_authors: tuple[str, ...] = DEFAULT_TRUSTED_REVIEW_AUTHORS,
) -> tuple[str, bool]:
    # kind: pipeline dispatches a detached systemd-run unit and returns immediately —
    # tick must never block on the multi-hour orchestrator run (issue 026). Checked first
    # since config_file.py already rejects `checks:` on a pipeline job (mutually exclusive
    # dispatch paths); the order here is belt-and-braces, not load-bearing.
    if job.kind == "pipeline":
        return _process_pipeline_job(job, history_path, client=client, now=now)

    # Audit jobs (issue 057) run an audit skill/command, diff its findings against the
    # ledger, and dispatch fixes only for new/regressed findings. Schedule guards match
    # the gated path; the "gate" is the report diff, not a checks list.
    if job.kind == "audit":
        return _process_audit_job(job, history_path, client=client, now=now)

    # Gated jobs follow the same schedule guards but run gate checks + dispatch
    # instead of execute_run when their cron fires (issue 049: kind is the SSOT).
    if job.kind == "gated":
        return _process_gated_job(
            job,
            history_path,
            client=client,
            now=now,
            trusted_review_authors=trusted_review_authors,
        )

    with tick_lock(default_lock_path()) as acquired:
        if not acquired:
            return _skip_on_tick_lock(job)
        pending = _decide_routine_job(
            job,
            history_path,
            client=client,
            now=now,
            trusted_review_authors=trusted_review_authors,
        )
    return _finish_dispatch(pending, client=client)


def _decide_routine_job(
    job: Job,
    history_path: Path,
    *,
    client: HerdrClient,
    now: datetime,
    trusted_review_authors: tuple[str, ...],
) -> tuple[str, bool] | _PendingDispatch:
    records = read_job(history_path, job.name)
    if not records:
        append(
            history_path, HistoryRecord.new(ts=now, job=job.name, state="registered")
        )
        return f"{job.name}: registered", False

    open_run_skip = _guard_open_run(
        job, history_path, client=client, now=now, records=records
    )
    if open_run_skip is not None:
        return open_run_skip

    live_skip = _skip_if_agent_live(
        job,
        history_path,
        client=client,
        now=now,
        live_check=_live_agent_exists,
    )
    if live_skip is not None:
        return live_skip

    return _fire_triggers(
        job,
        history_path,
        client=client,
        now=now,
        trusted_review_authors=trusted_review_authors,
        live_check=_live_agent_exists,
    )


def _process_pipeline_job(
    job: Job, history_path: Path, *, client: HerdrClient, now: datetime
) -> tuple[str, bool]:
    """Decide a kind: pipeline job under the brief global lock, then launch under its
    per-job lock (issues 026, 079). Reconcile records belong to the decision phase; the
    launch itself is the per-job dispatch."""
    with tick_lock(default_lock_path()) as acquired:
        if not acquired:
            return _skip_on_tick_lock(job)
        pending = _decide_pipeline_job(job, history_path, client=client, now=now)
    return _finish_dispatch(pending, client=client)


def _decide_pipeline_job(
    job: Job, history_path: Path, *, client: HerdrClient, now: datetime
) -> tuple[str, bool] | _PendingDispatch:
    records = read_job(history_path, job.name)
    run = open_run(records)
    # Checked here too, under the lock: the run may have ended since `run_tick` looked.
    if not job.enabled and run is None:
        return f"{job.name}: skipped (disabled)", False
    if not records:
        append(
            history_path, HistoryRecord.new(ts=now, job=job.name, state="registered")
        )
        return f"{job.name}: registered", False

    # Every path through here returns before a dispatch, so a disabled job launches nothing.
    if run is not None:
        if _pipeline_run_is_live(client, job, history_path, now=now):
            return f"{job.name}: skipped (already running)", False

        if run.run_id is None:
            raise RuntimeError(f"{job.name}: open pipeline run record has no run_id")
        bare_run_id = _bare_pipeline_run_id(job.name, run.run_id)
        ending = Run(
            job, history_path, client, now, dispatched_occurrence(records, run.run_id)
        )
        report_path = pipeline_report_path(bare_run_id)
        report_text = ""
        if report_path.exists():
            try:
                report_text = report_path.read_text()
            except OSError, ValueError:
                report_text = ""

        if report_text.strip():
            state, reason = _classify_pipeline_outcome(report_text)
            # design.md G-17: a report that says "done" is only trusted if the run
            # actually ran its stages in independent sessions. A faked/incomplete
            # `stage_sessions` downgrades it to failed — the PR (if any) is
            # single-session work and needs a human, not a green checkmark.
            if state == "done":
                independence_issue = _pipeline_stage_independence_issue(bare_run_id)
                if independence_issue is not None:
                    state, reason = "failed", "stage_independence_unverified"
                    log.warning(
                        "%s: run %s reported done but %s",
                        job.name,
                        bare_run_id,
                        independence_issue,
                    )
            # The pipeline's one message: `pipeline_run` sends none. `skipped` stays
            # quiet, as prepare already wrote the report and no agent ever ran (issue
            # 052/054 phase A).
            see = f"see {report_path}"
            body = see if state == "done" else f"{reason or 'unknown'}; {see}"
            summary = f"{job.name}: {state}"
            if state not in ("done", "skipped"):
                summary += f" ({reason})"
            outcome = ending.end(
                state,
                reason,
                report=report_path,
                facts=HistoryExtra(pipeline_run_id=bare_run_id),
                notice=Notice(body=body),
                summary=summary,
            )
            # No run-level fallback_model relaunch, unlike the routine-job path: a quota
            # wedge already resumed the stage on `StageSpec.fallback_model` inside
            # `pipeline_run`, so a `quota_exhausted` report means that resume was not
            # possible (the session id could not be read). A relaunch could not change the
            # stage models (they are pinned in `pipeline_stages.py`, and the launcher
            # ignores `--model`), so it only redid the night from scratch on the same
            # exhausted Zen models.
            if state not in ("done", "skipped") and job.enabled:
                _maybe_schedule_retry(job, history_path, ending.occurrence)
            return outcome

        # No usable report yet. This is deliberately *not* "agent gone => failed": the
        # window between systemd-run returning and the launcher script's `herdr agent
        # start` landing (workspace create + a settle sleep) looks identical from here —
        # a naive check would kill a perfectly healthy run's history record on the very
        # next tick. Only a report (handled above) or a genuinely stale deadline (handled
        # below) is allowed to close this run out. After a reboot the watchdog decides
        # (resume or report), so the deadline is held until it has had its chance.
        if not is_stale(job, run, now=now) or _waiting_for_watchdog_after_reboot(
            bare_run_id, now=now
        ):
            return f"{job.name}: in flight ({run.run_id})", False

        outcome = ending.end(
            "failed", "no_report", facts=HistoryExtra(pipeline_run_id=bare_run_id)
        )
        # The run is past its deadline, and `_pipeline_run_is_live` (above) found it dead,
        # or done with a report that cannot be read, or could not look. A dead run's
        # worktree keeps its issue claimed until the watchdog writes a report, so a retry
        # that comes before that can pick another issue, or end `no_feature`.
        if job.enabled:
            _maybe_schedule_retry(job, history_path, ending.occurrence)
        return outcome

    live_skip = _skip_if_agent_live(
        job,
        history_path,
        client=client,
        now=now,
        live_check=_live_agent_exists,
    )
    if live_skip is not None:
        return live_skip

    records = read_job(history_path, job.name)
    due = decide(job, records, now=now)
    retry = _retry_pending_dispatch(
        job,
        history_path,
        records,
        due,
        client=client,
        now=now,
        trusted_review_authors=DEFAULT_TRUSTED_REVIEW_AUTHORS,
        live_check=_live_agent_exists,
    )
    if retry is not None:
        return retry

    # Request-only (issue 075). After the reconcile block above, so a run started by `run` or
    # `/job` still gets reconciled; nothing to decide and nothing to report missed.
    if isinstance(due, NotScheduled):
        return f"{job.name}: not due (request only)", False

    if isinstance(due, NotDue):
        return f"{job.name}: not due", False

    if due.decision == Decision.MISSED:
        # Unlike a routine job's ~2h default grace, PIPELINE_CATCH_UP_MINUTES is tight
        # enough that a starved night (tick busy dispatching other jobs) is a real,
        # not just theoretical, way to land here — silently losing a whole night's run
        # is worse for a nightly job than for a 5-min routine, so `pass_over` tells
        # whenever on_missed asks for that (the deploy example sets on_missed: notify).
        pass_over(
            job,
            history_path,
            client=client,
            now=now,
            state="missed",
            reason="outside_catch_up_window",
            facts=HistoryExtra(scheduled_for=due.occurrence.isoformat()),
        )
        return f"{job.name}: missed", False

    # Decision.RUN
    return _pending_occurrence(
        job,
        history_path,
        Occurrence(
            make_run_id(job.name, due.occurrence),
            HistoryExtra(
                trigger=TRIGGER_CRON,
                scheduled_for=due.occurrence.isoformat(),
                late_seconds=due.late_seconds,
            ),
        ),
        client=client,
        trusted_review_authors=DEFAULT_TRUSTED_REVIEW_AUTHORS,
        live_check=_live_agent_exists,
    )
