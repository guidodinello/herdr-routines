"""`herdr-routines scheduled`: what's scheduled, per config (jobs.d/ or jobs.yaml).

Read-only view over `config.load_config()` output: for every job (disabled ones
included and marked), the next cron fire reuses `schedule.occurrences_since`
(the exact croniter + ZoneInfo enumeration `tick.decide()` uses, including its DST
fall-back dedup) so the table can never disagree with what tick would do. Which cron
the tick reads, and how long it lets a run take, are `effective_cron` and `run_limit_ms`
here, shared with `status` and the digest. Last-run state (and the time that terminal
record was written) comes from `history.last_terminal_run`.
"""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from herdr_routines.config import Job, RoutinesConfig
from herdr_routines.gated_event_flow import _event_trigger_for
from herdr_routines.history import last_terminal_run
from herdr_routines.pipeline_flow import PIPELINE_RECONCILE_GRACE_MS
from herdr_routines.schedule import occurrences_since
from herdr_routines.table import render_table

# Upper bound for next-fire search; a valid crontab fires at least once a year except
# for leap-day-only expressions ("0 0 29 2 *"), which legitimately render as "never".
NEXT_FIRE_HORIZON = timedelta(days=366)


def effective_cron(job: Job) -> str | None:
    """The cron the tick decides on, or None when it decides on none: an event / request
    only job, or a gated job whose `github_event` check is its trigger (issue 077).

    A routine with both a cron and an event trigger still uses its cron."""
    _, event_is_gate = _event_trigger_for(job)
    return None if event_is_gate else job.cron


def run_limit_ms(job: Job) -> int:
    """How long the tick counts a `running` record of this job as live, before the
    `STALE_MARGIN` that `history.is_currently_running` adds itself. Mirrors the limits
    `tick` passes per kind."""
    if job.kind == "pipeline":
        return job.require_deadline_ms() + PIPELINE_RECONCILE_GRACE_MS
    if job.kind == "audit":
        return job.require_audit().timeout_ms + job.timeout_ms
    if job.kind == "gated":
        return job.timeout_ms
    return job.timeout_ms * max(1, job.max_targets_per_run)


def next_fire_at(cron: str, timezone: str, *, now: datetime) -> datetime | None:
    """First occurrence strictly after `now`, in the job's timezone, using the same
    occurrence enumeration (and DST dedup) as schedule.decide()."""
    horizon = now.astimezone(UTC) + NEXT_FIRE_HORIZON
    occurrences = occurrences_since(cron, timezone, now, horizon)
    return occurrences[0] if occurrences else None


@dataclass(frozen=True, slots=True)
class ScheduledRow:
    name: str
    enabled: bool
    # None for a job the tick runs on no cron (see `effective_cron`).
    cron: str | None
    timezone: str
    next_fire: datetime | None
    last_state: str | None
    last_run_at: datetime | None


def build_scheduled_rows(
    config: RoutinesConfig, history_path: Path, *, now: datetime
) -> list[ScheduledRow]:
    rows = []
    for job in config.jobs:
        last = last_terminal_run(history_path, job.name)
        cron = effective_cron(job)
        rows.append(
            ScheduledRow(
                name=job.name,
                enabled=job.enabled,
                cron=cron,
                timezone=job.timezone,
                # Disabled jobs still show their would-be next fire, marked inactive —
                # a disabled job's schedule must stay inspectable (spec criterion 4).
                next_fire=next_fire_at(cron, job.timezone, now=now)
                if cron is not None
                else None,
                last_state=last.state if last else None,
                last_run_at=last.ts if last else None,
            )
        )
    return rows


def _local(when: datetime, timezone: str) -> str:
    return when.astimezone(ZoneInfo(timezone)).strftime("%Y-%m-%d %H:%M %Z")


def _format_next_fire(row: ScheduledRow) -> str:
    """A disabled job keeps its would-be schedule visible (spec 20260825T070012Z §Risks:
    "still computes next-fire but marks it inactive") but parenthesised, so a time that
    will never actually arrive can't be misread as a live schedule."""
    if row.cron is None:
        return "-"
    if row.next_fire is None:
        return "never (within 1y)"
    rendered = _local(row.next_fire, row.timezone)
    return rendered if row.enabled else f"({rendered})"


def _format_last_run(row: ScheduledRow) -> str:
    """Outcome plus when that outcome was recorded. The state alone can't distinguish a
    job that failed an hour ago from one that failed a month ago."""
    if row.last_state is None:
        return "never run"
    if row.last_run_at is None:
        return row.last_state
    return f"{row.last_state} {_local(row.last_run_at, row.timezone)}"


def render_scheduled(rows: list[ScheduledRow]) -> str:
    return render_table(
        ["JOB", "ENABLED", "CRON", "TZ", "NEXT FIRE", "LAST RUN"],
        [
            [
                row.name,
                "ENABLED" if row.enabled else "DISABLED",
                row.cron or "-",
                row.timezone,
                _format_next_fire(row),
                _format_last_run(row),
            ]
            for row in rows
        ],
    )
