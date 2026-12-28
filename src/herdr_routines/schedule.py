"""Whether a job is due, whether a run of it is open, and how long a run may take.

Pure: takes the job, its history records and `now` as arguments rather than reading the clock
or the history file itself, so every case in docs/plan-v1.md §4 is exercisable without mocking
time or touching disk. See test_schedule.py for the cases that actually matter
(never-run-before, grace window, latest-occurrence-only, DST fall-back).

What a caller must know:

- `records` are this job's records, oldest first.
- Order in the tick: `open_run` first. If that makes the caller append a record
  (`interrupted_unknown`), read again before `decide`, because the new record moves the base.
- Which records use up a cron occurrence: any terminal record of a cron run, or one with no
  trigger, uses up every occurrence up to its time; `agent_name_live` and `missed` do. Skips
  whose reason leaves the occurrence owed (`reasons.rule`) do not, nor does any off-schedule
  run, nor a row about one PR, target or event.
- "Ends its run" is a separate rule: a `checkout_busy` skip with a `run_id` ends the run and
  leaves the occurrence owed.
- A pending retry (`retry.py`) goes before the cron answer. While an event run's retry waits
  out its backoff, a due cron occurrence waits too, and with a short `catch_up_minutes` it can
  end as `missed`. Kept on purpose: running the cron first would lose the retry, since the
  ending of that run resolves it, though a row about one PR, target or event does not.
- Errors: `run_limit_ms` and what builds on it raise for a pipeline job with no `deadline_ms`
  or an audit job with no `audit`. `load_config` never builds one.
"""

from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import Enum
from itertools import takewhile
from typing import Literal, TypedDict
from zoneinfo import ZoneInfo

from croniter import CroniterBadDateError, croniter

from herdr_routines.config import MULTI_TARGET_SELECTORS, GateCheck, Job
from herdr_routines.history import (
    STALE_MARGIN,
    TERMINAL_STATES,
    TRIGGER_CRON,
    HistoryRecord,
)
from herdr_routines.reasons import rule

# How far past `deadline_ms` tick waits for a terminal report before declaring a silently
# dead orchestrator itself. Deliberately generous — pipeline_watchdog.py is the fast path
# (deadline + 30min grace, checked every 15min) and normally writes the report long before
# this trips; this is the slow backstop for "the watchdog timer itself isn't running"
# (the documented "Known limitation": issue 026 doesn't promise a bound tighter than this).
PIPELINE_RECONCILE_GRACE_MS = 60 * 60 * 1000  # 1h

# Worktree add/remove and pr_health polling, on top of a run's own agents and checks.
GATE_SLOP_MS = 60_000

# Upper bound for next-fire search. A cron with no fire within it renders as "never": one
# for the leap day only ("0 0 29 2 *") can be years away, and some have no fire left at all.
NEXT_FIRE_HORIZON = timedelta(days=366)

# Where `ever_fires` looks: croniter's year field runs from 1970 to 2099, and it searches
# strictly after its start. Both are fixed, so that the answer for a cron never changes with
# the day it is asked.
_YEAR_FIELD_START = datetime(1969, 12, 31, tzinfo=UTC)
_YEAR_FIELD_SPAN = 130


class Decision(Enum):
    NOT_SCHEDULED = "not_scheduled"
    NOT_DUE = "not_due"
    RUN = "run"
    MISSED = "missed"  # too late to catch up; nothing to run


class _SkippedFields(TypedDict, total=False):
    """The collapsed-earlier-occurrences fields, absent entirely when nothing was skipped —
    hence total=False. Same reason as runner._CommonOutcomeFields: an untyped dict widens to
    its join type and mypy rejects the `**` splat. Erased at runtime."""

    skipped_occurrences: int
    skipped_first: datetime
    skipped_last: datetime


@dataclass(frozen=True, slots=True)
class NotScheduled:
    """The tick runs this job on no cron: an event or request only job, or its event check
    is its gate."""

    decision: Literal[Decision.NOT_SCHEDULED] = Decision.NOT_SCHEDULED


@dataclass(frozen=True, slots=True)
class NotDue:
    """No cron occurrence is owed."""

    decision: Literal[Decision.NOT_DUE] = Decision.NOT_DUE


@dataclass(frozen=True, slots=True)
class Due:
    """RUN or MISSED: both carry the occurrence they act on, so one class with a
    `decision` tag is enough."""

    decision: Literal[Decision.RUN, Decision.MISSED]
    occurrence: datetime  # the occurrence to run, or the one reported as missed
    late_seconds: float
    skipped_occurrences: int = 0  # earlier occurrences in the interval, collapsed
    skipped_first: datetime | None = None
    skipped_last: datetime | None = None
    # The last scheduled terminal record, the base the occurrences were counted from;
    # None for a job that has none yet.
    counted_from: HistoryRecord | None = None


ScheduleResult = NotScheduled | NotDue | Due


def _occurrences_after(cron: str, tz_name: str, after: datetime) -> Iterator[datetime]:
    """Every occurrence strictly after `after` (tz-aware), in order, as datetimes in tz_name.
    Ends when croniter finds no further date, which it looks for up to 50 years ahead.

    When the clocks go back, an hour of local times comes twice. As in Debian's cron, a cron
    at a set time runs at the first of the two only, and one whose minute or hour field starts
    with `*` runs at both. The rule looks at the occurrence alone, not at what else was asked
    for in the same call: a tick asks again every few minutes (issue 116). croniter itself
    leaves out the second pass for some wildcard crons limited to certain dates: in
    Europe/Madrid `*/5 2 25 10 *` gives 12 runs in 2026, and `*/5 2 * * *` gives 24 that
    day."""
    it = croniter(cron, after.astimezone(ZoneInfo(tz_name)))
    # The fields as written, with `@hourly` and the like spelled out.
    minute, hour = it.expressions[:2]
    at_set_time = not minute.startswith("*") and not hour.startswith("*")
    while True:
        # Ended here and not in the callers: one that reads past a cron's last date would
        # lose that date too.
        try:
            occurrence = it.get_next(datetime)
        except CroniterBadDateError:
            return
        # `fold` is 1 only on the second pass over a repeated local time.
        if not (at_set_time and occurrence.fold):
            yield occurrence


def ever_fires(cron: str) -> bool:
    """Whether any date matches `cron`, past ones included: `0 0 30 2 *` has none."""
    dates = croniter(
        cron, _YEAR_FIELD_START, max_years_between_matches=_YEAR_FIELD_SPAN
    )
    try:
        dates.get_next(datetime)
    except CroniterBadDateError:
        return False
    return True


def occurrences_since(
    cron: str, tz_name: str, since: datetime, now: datetime
) -> list[datetime]:
    """All cron occurrences in the half-open interval (since, now], in tz_name, returned as
    tz-aware datetimes. `since` and `now` must both be tz-aware."""
    return list(
        takewhile(lambda at: at <= now, _occurrences_after(cron, tz_name, since))
    )


def next_occurrence_after(cron: str, tz_name: str, after: datetime) -> datetime | None:
    """The next cron occurrence strictly after `after`, for `next_fire`, or None if no date
    is left."""
    return next(_occurrences_after(cron, tz_name, after), None)


def effective_cron(job: Job) -> str | None:
    """The cron the tick decides on, or None when it decides on none: an event / request
    only job, or a gated job whose `github_event` check is its trigger (issue 077).

    A routine with both a cron and an event trigger still uses its cron."""
    _, event_is_gate = event_trigger_for(job)
    return None if event_is_gate else job.cron


def event_trigger_for(job: Job) -> tuple[GateCheck | None, bool]:
    """The job's event trigger, and whether it is a gated `github_event` check moved onto
    the trigger path (issue 077).

    `load_config` sets `trigger_event` for such a job; a directly-built `Job` may still
    carry only the check, so infer it here too. The second element is True only for the
    migrated form: it keeps 014's per-event budget and skips the cron path, since the
    check *is* the gate."""
    if job.kind == "gated":
        for check in job.checks or ():
            if check.kind == "github_event":
                return (job.trigger_event or check), True
    return job.trigger_event, False


def next_fire(job: Job, *, now: datetime) -> datetime | None:
    """The next cron fire, strictly after `now` and in the job's timezone, or None with no
    cron or none within `NEXT_FIRE_HORIZON`."""
    cron = effective_cron(job)
    if cron is None:
        return None
    fire = next_occurrence_after(cron, job.timezone, now)
    if fire is None or fire > now.astimezone(UTC) + NEXT_FIRE_HORIZON:
        return None
    return fire


def _is_off_schedule(record: HistoryRecord) -> bool:
    trigger = (record.extra or {}).get("trigger")
    return trigger is not None and trigger != TRIGGER_CRON


def _last_scheduled_run(records: Sequence[HistoryRecord]) -> HistoryRecord | None:
    """The last terminal record of a scheduled run, skipping those of off-schedule runs
    (issues 074, 075): `decide` counts from it, so a manual, request or event run never
    consumes the next cron occurrence or shifts the missed-run window.

    A terminal record is off-schedule when its own `trigger` is not `cron`, or when the latest
    `running` record before it with the same run_id does. The second clause covers the
    terminals the gated / review / audit cycles write without knowing the trigger, and the
    `interrupted_unknown` / pipeline-reconcile records, which reuse the run's run_id. "Latest
    before it" keeps `run --run-id <scheduled run_id>` from un-counting that run's original
    scheduled terminal record.

    Rows about one PR, target or event are ignored, as in `open_run`. So are records whose
    reason leaves the occurrence owed (issue 079). A
    `collapsed_earlier_occurrences` record reports occurrences skipped *before* the one now
    being dispatched; a `dispatch_in_flight` or `checkout_busy` skip reports that a
    dispatcher lost a lock, and a `quota_wait` skip that the model cannot be asked yet.
    Counting any of them would let contention, or a refused manual run, consume a cron
    occurrence that no run has served."""
    off_schedule_run_ids: set[str] = set()
    scheduled: HistoryRecord | None = None
    for record in records:
        if record.state == "running" and record.run_id:
            if _is_off_schedule(record):
                off_schedule_run_ids.add(record.run_id)
            else:
                off_schedule_run_ids.discard(record.run_id)
        elif record.state in TERMINAL_STATES:
            # A row about one PR is written before the run ends, which can end owed.
            if is_progress(record):
                continue
            if rule((record.extra or {}).get("reason")).owed == "occurrence":
                continue
            off_schedule = _is_off_schedule(record) or (
                record.run_id is not None and record.run_id in off_schedule_run_ids
            )
            if not off_schedule:
                scheduled = record
    return scheduled


def decide(
    job: Job, records: Sequence[HistoryRecord], *, now: datetime
) -> ScheduleResult:
    """What the job's cron asks for at `now`. A disabled job is never owed a run.

    The occurrences owed are those after the last scheduled terminal record. A job that has
    none counts from its first record (its registration), so a brand-new job does not
    immediately backfill (docs/plan-v1.md §4 step 1); with no record at all nothing is owed.
    """
    cron = effective_cron(job)
    if cron is None:
        return NotScheduled()
    if not job.enabled:
        return NotDue()
    last = _last_scheduled_run(records)
    if last is not None:
        since = last.ts
    else:
        since = records[0].ts if records else now
    occurrences = occurrences_since(cron, job.timezone, since, now)

    if not occurrences:
        return NotDue()

    latest = occurrences[-1]
    earlier = occurrences[:-1]
    late = now - latest
    grace = timedelta(minutes=job.catch_up_minutes)

    skipped_kwargs: _SkippedFields = {}
    if earlier:
        skipped_kwargs = {
            "skipped_occurrences": len(earlier),
            "skipped_first": earlier[0],
            "skipped_last": earlier[-1],
        }

    if late <= grace:
        return Due(
            decision=Decision.RUN,
            occurrence=latest,
            late_seconds=late.total_seconds(),
            counted_from=last,
            **skipped_kwargs,
        )

    return Due(
        decision=Decision.MISSED,
        occurrence=latest,
        late_seconds=late.total_seconds(),
        counted_from=last,
        **skipped_kwargs,
    )


def is_progress(record: HistoryRecord) -> bool:
    """Whether a record reports on one PR, target or event, and so does not end its run.
    An ending that carries an `event_id` (`no_target`, `selector_failed`) copies the
    occurrence, so it has a `trigger` too."""
    extra = record.extra or {}
    return "pr_number" in extra or ("event_id" in extra and "trigger" not in extra)


def open_run(records: Sequence[HistoryRecord]) -> HistoryRecord | None:
    """The latest `running` record whose run has not written its own ending since, however
    old. An ending before it is an earlier pass's: a cron run that a busy checkout ended is
    served again under the same run_id.

    A row about one PR, target or event reports progress and does not end the run: it has a
    `pr_number`, or an `event_id` and no `trigger`. A `running` row that names an event or a
    target belongs to its run like any other, and the first one of a gated job's polled
    event run opens that run."""
    ended: set[str] = set()
    for record in reversed(records):
        if record.state == "running":
            return None if record.run_id in ended else record
        if (
            record.run_id
            and record.state in TERMINAL_STATES
            and not is_progress(record)
        ):
            ended.add(record.run_id)
    return None


def is_stale(job: Job, run: HistoryRecord, *, now: datetime) -> bool:
    """Whether `run` is older than `run_limit_ms(job)` plus `STALE_MARGIN`. Stale by time
    only: a held job lock proves a run alive, and only the tick can probe it."""
    limit = timedelta(milliseconds=run_limit_ms(job))
    return now > run.ts + limit + STALE_MARGIN


def run_limit_ms(job: Job) -> int:
    """How long one run of this job may take before its `running` record is stale."""
    if job.kind == "pipeline":
        return job.require_deadline_ms() + PIPELINE_RECONCILE_GRACE_MS
    if job.kind == "audit":
        # One run spans the audit and the fix worker.
        return job.require_audit().timeout_ms + job.timeout_ms
    if job.kind == "gated":
        # A PR gate runs its workers one after the other inside one run (issue 112).
        return job.timeout_ms * (job.max_workers_per_tick if job.target == "pr" else 1)
    # A multi-target run (issue 076) acts on one target after the other.
    return job.timeout_ms * max(1, job.max_targets_per_run)


def tick_budget_ms(job: Job) -> int:
    """The longest one run can hold the tick's process, for systemd's TimeoutStartSec: the
    run limit plus agent starts, checks and worktree work, and 0 for a detached pipeline."""
    # kind: pipeline never runs in the tick process — it launches a detached
    # systemd-run unit and returns immediately (issue 026) — so it contributes
    # nothing to tick's own worst-case sequential runtime.
    if job.kind == "pipeline":
        return 0
    # kind: audit (issue 058) runs the audit, then at most one fix worker, in
    # sequence. A skill audit is an agent, so it waits on start_timeout_ms too — one
    # start per agent.
    if job.kind == "audit":
        agent_starts = 1 if job.require_audit().command is not None else 2
        return agent_starts * job.start_timeout_ms + GATE_SLOP_MS + run_limit_ms(job)
    if job.kind == "gated":
        # A gated job with checks runs gate checks plus dispatches up to
        # max_workers_per_tick fix workers sequentially, each bounded by timeout_ms on top
        # of the job's start timeout. For base-target: start + gate_slop +
        # sum(check.timeout_ms) + timeout_ms (worker re-runs checks inside timeout_ms).
        # For pr-target each worker may also re-run all checks.
        gate_time_ms = sum(c.timeout_ms for c in job.require_checks())
        check_runs = (
            1 if job.require_target() == "base" else 1 + job.max_workers_per_tick
        )
        return (
            job.start_timeout_ms
            + GATE_SLOP_MS
            + gate_time_ms * check_runs
            + run_limit_ms(job)
        )
    # A multi-target run (issue 076) acts on one target at a time, each bounded by start +
    # run, plus the worktree/gh slop once. Retries run on later ticks (issue 088), so one
    # tick never runs more than one attempt per job. Jobs are still dispatched
    # sequentially; only the lock held across them narrowed (issue 079).
    slop_ms = GATE_SLOP_MS if job.pick in MULTI_TARGET_SELECTORS else 0
    starts_ms = max(1, job.max_targets_per_run) * job.start_timeout_ms
    return slop_ms + starts_ms + run_limit_ms(job)
