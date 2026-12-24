"""`herdr-routines scheduled`: what's scheduled, per config (jobs.d/ or jobs.yaml).

Read-only view over `config_file.load_config()` output: for every job (disabled ones
included and marked), which cron the tick reads and when it next fires come from
`schedule.effective_cron` and `schedule.next_fire`, so the table can never disagree with
what tick would do. Last-run state (and the time that terminal record was written) comes
from `history.last_terminal_run`.
"""

from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from herdr_routines.config import RoutinesConfig
from herdr_routines.history import last_terminal_run
from herdr_routines.schedule import effective_cron, next_fire
from herdr_routines.table import render_table


@dataclass(frozen=True, slots=True)
class ScheduledRow:
    name: str
    enabled: bool
    # None for a job the tick runs on no cron (see `schedule.effective_cron`).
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
                next_fire=next_fire(job, now=now),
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
