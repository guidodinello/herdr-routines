"""Pure policy for retries scheduled across ticks (issue 088).

No clock reads, no history writes, no sleeping: the tick asks these functions what a
pending retry means and appends the records they build. Backoff is measured in timer
intervals (`TICK_INTERVAL_SECONDS`), so a retry costs a later tick rather than blocking
the current one on a sleep while the global lock is held.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Final, Literal

from herdr_routines.config import Job
from herdr_routines.dispatch_common import Occurrence
from herdr_routines.history import (
    TERMINAL_STATES,
    TRIGGER_CRON,
    TRIGGER_EVENT,
    HistoryExtra,
    HistoryRecord,
)
from herdr_routines.reasons import rule
from herdr_routines.runner import make_run_id
from herdr_routines.schedule import Due, ScheduleResult, is_progress

TICK_INTERVAL_SECONDS = 300
RETRY_PENDING_REASON: Final = "retry_pending"
RETRY_DROPPED_REASON: Final = "retry_dropped"
RetryDecision = Literal["drop", "due", "wait"]


@dataclass(frozen=True, slots=True)
class PendingRetry:
    """An unresolved `scheduled` marker, decoded from its history record."""

    run_id: str | None
    attempt: int
    max_retries: int
    trigger: str
    reason: str
    failed_at: datetime
    due_at: datetime
    # `event_id` and `event_number` of an event run, empty for any other.
    event: HistoryExtra


def event_of(extra: Mapping[str, object]) -> HistoryExtra:
    """The event a run is about, read back from one of its rows."""
    event = HistoryExtra()
    event_id = extra.get("event_id")
    number = extra.get("event_number")
    if isinstance(event_id, str):
        event["event_id"] = event_id
    if isinstance(number, int):
        event["event_number"] = number
    return event


def retry_due_at(failed_at: datetime, attempt_index: int) -> datetime:
    """`failed_at` plus 1, 2 or 4 timer intervals for attempt index 0, 1 or 2."""
    return failed_at + timedelta(seconds=TICK_INTERVAL_SECONDS * 2**attempt_index)


def pending_retry(records: list[HistoryRecord]) -> PendingRetry | None:
    """The latest `retry_pending` marker that no later terminal run has resolved.

    A `running` record, or a contention skip such as `checkout_busy`, leaves the marker
    pending: the retry is still owed. So does a row about one PR, target or event. A real
    terminal record, or a `retry_dropped` skip, resolves it.
    """
    pending: PendingRetry | None = None
    for record in records:
        extra = record.extra or {}
        reason = extra.get("reason")
        if record.state == "scheduled" and reason == RETRY_PENDING_REASON:
            due = extra.get("retry_due_at")
            attempt = extra.get("attempt")
            if not isinstance(due, str) or not isinstance(attempt, int):
                continue
            retry_of = extra.get("retry_of")
            max_retries = extra.get("max_retries")
            trigger = extra.get("trigger")
            eligible = extra.get("retry_eligible_reason")
            pending = PendingRetry(
                run_id=retry_of if isinstance(retry_of, str) else None,
                attempt=attempt,
                max_retries=max_retries if isinstance(max_retries, int) else 0,
                trigger=trigger if isinstance(trigger, str) else TRIGGER_CRON,
                reason=eligible if isinstance(eligible, str) else "",
                failed_at=record.ts,
                due_at=datetime.fromisoformat(due),
                event=event_of(extra),
            )
            continue
        # A row about one PR is written before the run ends, which can end still owing.
        if pending is None or is_progress(record):
            continue
        if (
            record.state == "skipped"
            and reason == RETRY_DROPPED_REASON
            or record.state in TERMINAL_STATES
            and rule(reason).owed == "nothing"
        ):
            pending = None
    return pending


def dispatched_occurrence(records: list[HistoryRecord], run_id: str) -> Occurrence:
    """Rebuild, from its history, the occurrence a later tick is reconciling.

    It is read from the latest `running` record of the run that has a `trigger`, since `run
    --run-id` can reuse the `run_id` of an older run. A watchdog resume appends one too,
    which copies `trigger` and `attempt` only from issue 107 on. A run with no `trigger` at
    all predates issue 075 and was started by cron.

    That record is the launch, except in a run that writes a row for each worker it starts
    (issues 125, 128): there it is the row of the last one, with the same `trigger`. So the
    ending of a killed event run can name an event that already has its result, or one that
    the launch of a run somebody asked for did not name. That is harmless:
    `attempt_count_for_event` never reads that ending, so it costs the event no attempt."""
    launches = [
        r.extra or {} for r in records if r.state == "running" and r.run_id == run_id
    ]
    extra = next((e for e in reversed(launches) if "trigger" in e), launches[0])
    trigger = extra.get("trigger")
    occurrence_extra = HistoryExtra(
        trigger=trigger if isinstance(trigger, str) else TRIGGER_CRON
    )
    attempt = extra.get("attempt")
    if isinstance(attempt, int):
        occurrence_extra["attempt"] = attempt
    occurrence_extra.update(event_of(extra))
    return Occurrence(run_id, occurrence_extra)


def retry_decision(
    pending: PendingRetry, due: ScheduleResult, *, now: datetime
) -> RetryDecision:
    """Whether a pending retry is due now, superseded by a cron occurrence, or waiting.

    `due` is `schedule.decide`'s answer for the job. The retry is superseded only while an
    occurrence is owed. The retry of an event run is never superseded: it takes no cron
    occurrence's place, and the event is not polled again.

    The tick asks about a pending retry before it acts on `due`, so a due cron occurrence
    waits while an event run's retry waits out its backoff, and with a short
    `catch_up_minutes` it can end as `missed`. Running the cron first would lose the retry,
    since the ending of that run resolves it, though a row about one PR, target or event
    does not."""
    if isinstance(due, Due) and pending.trigger != TRIGGER_EVENT:
        return "drop"
    if now >= pending.due_at:
        return "due"
    return "wait"


def schedule_record(
    job: Job, failed: HistoryRecord, attempt: int, *, occurrence: Occurrence
) -> HistoryRecord:
    """Build the non-terminal `scheduled` marker for the next attempt of the `occurrence`
    that ended as `failed`."""
    extra = HistoryExtra(
        reason=RETRY_PENDING_REASON,
        trigger=occurrence.extra.get("trigger") or TRIGGER_CRON,
        attempt=attempt,
        max_retries=job.retry_attempts,
        retry_of=failed.run_id,
        retry_eligible_reason=str((failed.extra or {}).get("reason")),
        retry_due_at=retry_due_at(failed.ts, attempt - 1).isoformat(),
    )
    extra.update(event_of(occurrence.extra))
    return HistoryRecord.new(ts=failed.ts, job=job.name, state="scheduled", extra=extra)


def retry_occurrence(job: Job, pending: PendingRetry, *, now: datetime) -> Occurrence:
    """Build the ordinary occurrence a due retry dispatches through."""
    extra = HistoryExtra(
        trigger=pending.trigger,
        attempt=pending.attempt,
        max_retries=pending.max_retries,
        retried_from_run_id=pending.run_id or "",
    )
    extra.update(pending.event)
    return Occurrence(make_run_id(job.name, now), extra)
