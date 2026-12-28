from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from herdr_routines.config import AuditSpec, GateCheck, Job, RoutinesConfig
from herdr_routines.digest import digest_now
from herdr_routines.history import (
    STALE_MARGIN,
    HistoryRecord,
    HistoryState,
    append,
    read_job,
)
from herdr_routines.retry import pending_retry
from herdr_routines.schedule import (
    Decision,
    Due,
    NotDue,
    NotScheduled,
    decide,
    is_stale,
    open_run,
    run_limit_ms,
    tick_budget_ms,
)
from herdr_routines.scheduled import build_scheduled_rows
from herdr_routines.tick import run_tick
from tests.dispatch_modules import patch_dispatch
from tests.test_tick import FakeClient, make_job


def counted_from(job: Job, history: Path) -> HistoryRecord | None:
    """The record the schedule counts from, asked two days on, when a run is surely owed."""
    records = read_job(history, job.name)
    due = decide(job, records, now=records[-1].ts + timedelta(days=2))
    assert isinstance(due, Due)
    return due.counted_from


def _job(**overrides: Any) -> Job:
    job = Job(
        name="a",
        enabled=True,
        cron="0 3 * * *",
        repo=Path("/repo"),
        workspace="worktree",
        base="main",
        agent_kind="claude",
        model=None,
        prompt="",
        timeout_ms=60_000,
        start_timeout_ms=30_000,
        catch_up_minutes=120,
        timezone="UTC",
        on_missed="log",
    )
    return replace(job, **overrides)


def _decide(
    *,
    cron: str,
    timezone: str,
    catch_up_minutes: int,
    now: datetime,
    last_terminal: HistoryRecord | None,
    job_registered_at: datetime,
):
    records = [HistoryRecord(ts=job_registered_at, job="a", state="registered")]
    if last_terminal is not None:
        records.append(last_terminal)
    job = _job(cron=cron, timezone=timezone, catch_up_minutes=catch_up_minutes)
    return decide(job, records, now=now)


def test_never_run_before_does_not_backfill() -> None:
    """A brand-new daily job, registered just before now, must not immediately fire just
    because a nearer occurrence exists somewhere in the unbounded past (docs/plan-v1.md §4)."""
    registered_at = datetime(2026, 8, 22, 2, 59, 0, tzinfo=UTC)
    now = datetime(2026, 8, 22, 3, 0, 30, tzinfo=UTC)  # 30s after 03:00
    result = _decide(
        cron="0 3 * * *",
        timezone="UTC",
        catch_up_minutes=120,
        now=now,
        last_terminal=None,
        job_registered_at=registered_at,
    )
    # There IS an occurrence at 03:00 today, which is fine (it's after registration) —
    # the key assertion is that registration, not epoch, bounds the search.
    assert result.decision == Decision.RUN
    assert result.occurrence == datetime(2026, 8, 22, 3, 0, 0, tzinfo=UTC)


def test_never_run_before_registered_after_only_occurrence_is_not_due() -> None:
    """If the job was only just registered, well after today's occurrence already happened,
    it must not treat that (pre-registration) occurrence as due."""
    registered_at = datetime(
        2026, 8, 22, 5, 0, 0, tzinfo=UTC
    )  # registered after 03:00 fired
    now = datetime(2026, 8, 22, 5, 30, 0, tzinfo=UTC)
    result = _decide(
        cron="0 3 * * *",
        timezone="UTC",
        catch_up_minutes=120,
        now=now,
        last_terminal=None,
        job_registered_at=registered_at,
    )
    assert result.decision == Decision.NOT_DUE


def test_not_due_when_no_occurrence_in_window() -> None:
    last = HistoryRecord(
        ts=datetime(2026, 8, 22, 3, 0, 5, tzinfo=UTC), job="a", state="done"
    )
    now = datetime(2026, 8, 22, 3, 30, 0, tzinfo=UTC)
    result = _decide(
        cron="0 3 * * *",
        timezone="UTC",
        catch_up_minutes=120,
        now=now,
        last_terminal=last,
        job_registered_at=datetime(2026, 1, 1, tzinfo=UTC),
    )
    assert result.decision == Decision.NOT_DUE


def test_run_inside_grace_window() -> None:
    last = HistoryRecord(
        ts=datetime(2026, 8, 21, 3, 0, 5, tzinfo=UTC), job="a", state="done"
    )
    # Today's 03:00 occurrence, tick fires 40 minutes late (reboot).
    now = datetime(2026, 8, 22, 3, 40, 0, tzinfo=UTC)
    result = _decide(
        cron="0 3 * * *",
        timezone="UTC",
        catch_up_minutes=120,
        now=now,
        last_terminal=last,
        job_registered_at=datetime(2026, 1, 1, tzinfo=UTC),
    )
    assert result.decision == Decision.RUN
    assert result.occurrence == datetime(2026, 8, 22, 3, 0, 0, tzinfo=UTC)
    assert result.late_seconds == 40 * 60


def test_missed_outside_grace_window() -> None:
    last = HistoryRecord(
        ts=datetime(2026, 8, 21, 3, 0, 5, tzinfo=UTC), job="a", state="done"
    )
    now = datetime(2026, 8, 22, 6, 0, 0, tzinfo=UTC)  # 3h late, grace is 120 min
    result = _decide(
        cron="0 3 * * *",
        timezone="UTC",
        catch_up_minutes=120,
        now=now,
        last_terminal=last,
        job_registered_at=datetime(2026, 1, 1, tzinfo=UTC),
    )
    assert result.decision == Decision.MISSED
    assert result.occurrence == datetime(2026, 8, 22, 3, 0, 0, tzinfo=UTC)


def test_catch_up_zero_means_no_backfill_at_all() -> None:
    last = HistoryRecord(
        ts=datetime(2026, 8, 21, 3, 0, 5, tzinfo=UTC), job="a", state="done"
    )
    now = datetime(2026, 8, 22, 3, 0, 30, tzinfo=UTC)  # 30s late
    result = _decide(
        cron="0 3 * * *",
        timezone="UTC",
        catch_up_minutes=0,
        now=now,
        last_terminal=last,
        job_registered_at=datetime(2026, 1, 1, tzinfo=UTC),
    )
    assert result.decision == Decision.MISSED


def test_multiple_missed_occurrences_collapse_to_one_record() -> None:
    """An hourly job down for 8 hours should report one missed record with a count, not eight
    (docs/plan-v1.md §4 step 5) — and only the latest occurrence should actually run."""
    last = HistoryRecord(
        ts=datetime(2026, 8, 22, 0, 0, 5, tzinfo=UTC), job="a", state="done"
    )
    now = datetime(
        2026, 8, 22, 8, 5, 0, tzinfo=UTC
    )  # 8 occurrences missed (01:00..08:00)
    result = _decide(
        cron="0 * * * *",
        timezone="UTC",
        catch_up_minutes=120,
        now=now,
        last_terminal=last,
        job_registered_at=datetime(2026, 1, 1, tzinfo=UTC),
    )
    assert result.decision == Decision.RUN  # 08:00 is only 5 min late, within grace
    assert result.occurrence == datetime(2026, 8, 22, 8, 0, 0, tzinfo=UTC)
    assert result.skipped_occurrences == 7
    assert result.skipped_first == datetime(2026, 8, 22, 1, 0, 0, tzinfo=UTC)
    assert result.skipped_last == datetime(2026, 8, 22, 7, 0, 0, tzinfo=UTC)


def test_dst_fallback_fires_exactly_once() -> None:
    """Europe/Madrid falls back from CEST to CET on the last Sunday of October, at 03:00 local
    time (clocks go back to 02:00), so the local hour 02:00-03:00 happens twice. A job scheduled
    for 02:30 must fire once, not twice, in a zone we don't deploy in but should still get right
    (docs/plan-v1.md context: Montevideo has had no DST since 2015, so this can't be exercised
    against the real deployment timezone)."""
    tz = ZoneInfo("Europe/Madrid")
    last = HistoryRecord(
        ts=datetime(2026, 10, 24, 2, 30, 0, tzinfo=tz).astimezone(UTC),
        job="a",
        state="done",
    )
    # 2026-10-25 is DST fall-back Sunday in Europe/Madrid: 03:00 CEST -> 02:00 CET.
    # Ask right after the second local 02:30 has passed.
    now = datetime(2026, 10, 25, 2, 30, 0, tzinfo=tz).replace(fold=1).astimezone(
        UTC
    ) + timedelta(minutes=5)
    result = _decide(
        cron="30 2 * * *",
        timezone="Europe/Madrid",
        catch_up_minutes=120,
        now=now,
        last_terminal=last,
        job_registered_at=datetime(2026, 1, 1, tzinfo=UTC),
    )
    assert result.decision == Decision.RUN
    assert result.skipped_occurrences == 0  # exactly one fire, not two


def test_local_timezone_offset_from_utc_is_respected() -> None:
    """A cron of '0 3 * * *' in America/Montevideo (UTC-3) is 06:00 UTC, not 03:00 UTC."""
    last = HistoryRecord(
        ts=datetime(2026, 8, 21, 3, 0, 5, tzinfo=UTC), job="a", state="done"
    )
    now = datetime(2026, 8, 22, 6, 5, 0, tzinfo=UTC)
    result = _decide(
        cron="0 3 * * *",
        timezone="America/Montevideo",
        catch_up_minutes=120,
        now=now,
        last_terminal=last,
        job_registered_at=datetime(2026, 1, 1, tzinfo=UTC),
    )
    assert result.decision == Decision.RUN
    assert result.occurrence == datetime(2026, 8, 22, 6, 0, 0, tzinfo=UTC)


def _decide_at(now: datetime, catch_up_minutes: int):
    return _decide(
        cron="0 3 * * *",
        timezone="UTC",
        catch_up_minutes=catch_up_minutes,
        now=now,
        last_terminal=HistoryRecord(
            ts=datetime(2026, 8, 21, 3, 0, 5, tzinfo=UTC), job="a", state="done"
        ),
        job_registered_at=datetime(2026, 1, 1, tzinfo=UTC),
    )


def test_not_due_is_a_not_due_without_an_occurrence() -> None:
    result = _decide_at(datetime(2026, 8, 22, 2, 0, 0, tzinfo=UTC), 120)
    assert result == NotDue()
    assert not hasattr(result, "occurrence")


def test_run_and_missed_are_due_results_carrying_occurrence_and_lateness() -> None:
    run = _decide_at(datetime(2026, 8, 22, 3, 1, 0, tzinfo=UTC), 120)
    assert isinstance(run, Due)
    assert run.decision == Decision.RUN
    assert run.occurrence == datetime(2026, 8, 22, 3, 0, 0, tzinfo=UTC)
    assert run.late_seconds == 60.0

    missed = _decide_at(datetime(2026, 8, 22, 9, 0, 0, tzinfo=UTC), 120)
    assert isinstance(missed, Due)
    assert missed.decision == Decision.MISSED
    assert missed.occurrence == datetime(2026, 8, 22, 3, 0, 0, tzinfo=UTC)
    assert missed.late_seconds == 6 * 3600.0


# -- which records the schedule counts from -------------------------------------------

_LAST_NIGHT = datetime(2026, 8, 21, 3, 0, 5, tzinfo=UTC)
_DUE_NOW = datetime(2026, 8, 22, 3, 1, tzinfo=UTC)


def _record(
    ts: datetime,
    state: HistoryState,
    run_id: str | None = None,
    **extra: Any,
) -> HistoryRecord:
    return HistoryRecord(
        ts=ts, job="a", state=state, run_id=run_id, extra=extra or None
    )


def test_a_job_the_tick_runs_on_no_cron_is_not_scheduled() -> None:
    gate = GateCheck(kind="github_event", query="prs:labels")
    for job in (
        _job(cron=None, request=True),
        _job(kind="gated", target="pr", checks=(gate,)),
    ):
        assert decide(job, [], now=_DUE_NOW) == NotScheduled()


def test_a_job_with_no_record_owes_nothing() -> None:
    assert decide(_job(), [], now=_DUE_NOW) == NotDue()


@pytest.mark.parametrize(
    ("state", "reason", "uses_up"),
    [
        ("done", None, True),
        ("failed", "agent_start_failed", True),
        ("missed", "outside_catch_up_window", True),
        ("skipped", "agent_name_live", True),
        ("skipped", "dispatch_in_flight", False),
        ("skipped", "checkout_busy", False),
        ("skipped", "quota_wait", False),
        ("skipped", "retry_dropped", False),
        ("missed", "collapsed_earlier_occurrences", False),
    ],
)
def test_which_records_use_up_an_occurrence(
    state: HistoryState, reason: str | None, uses_up: bool
) -> None:
    last = _record(_LAST_NIGHT, "done")
    extra = {} if reason is None else {"reason": reason}
    after = _record(datetime(2026, 8, 22, 3, 0, 30, tzinfo=UTC), state, **extra)

    result = decide(_job(), [last, after], now=_DUE_NOW)

    if uses_up:
        assert result == NotDue()
    else:
        assert isinstance(result, Due)
        assert result.counted_from == last


@pytest.mark.parametrize(
    ("ending", "reason", "uses_up"),
    [("done", None, True), ("skipped", "checkout_busy", False)],
)
def test_a_row_about_one_pr_uses_up_no_occurrence(
    ending: HistoryState, reason: str | None, uses_up: bool
) -> None:
    """The run's ending says whether it served the occurrence, not a PR it looked at."""
    last = _record(_LAST_NIGHT, "done")
    at = datetime(2026, 8, 22, 3, 0, 30, tzinfo=UTC)
    extra = {} if reason is None else {"reason": reason}
    records = [
        last,
        _record(at, "running", "a-cron", trigger="cron"),
        _record(at, "skipped", "a-cron", pr_number=201),
        _record(at, ending, "a-cron", trigger="cron", **extra),
    ]

    result = decide(_job(), records, now=_DUE_NOW)

    if uses_up:
        assert result == NotDue()
    else:
        assert isinstance(result, Due)
        assert result.counted_from == last


@pytest.mark.parametrize(
    ("ending", "reason", "pending"),
    [("done", None, False), ("skipped", "checkout_busy", True)],
)
def test_a_row_about_one_pr_does_not_resolve_a_pending_retry(
    ending: HistoryState, reason: str | None, pending: bool
) -> None:
    extra = {} if reason is None else {"reason": reason}
    records = [
        _record(
            _LAST_NIGHT,
            "scheduled",
            reason="retry_pending",
            retry_due_at=_DUE_NOW.isoformat(),
            attempt=1,
        ),
        _record(_DUE_NOW, "running", "a-retry", trigger="cron"),
        _record(_DUE_NOW, "skipped", "a-retry", pr_number=201),
        _record(_DUE_NOW, ending, "a-retry", trigger="cron", **extra),
    ]

    assert (pending_retry(records) is not None) == pending


def test_an_off_schedule_run_uses_up_no_occurrence() -> None:
    last = _record(_LAST_NIGHT, "done")
    at = datetime(2026, 8, 22, 3, 0, 30, tzinfo=UTC)
    records = [
        last,
        _record(at, "running", "a-manual", trigger="manual"),
        _record(at, "done", "a-manual"),
    ]

    result = decide(_job(), records, now=_DUE_NOW)

    assert isinstance(result, Due)
    assert result.counted_from == last


# -- open and stale runs ---------------------------------------------------------------

_STARTED = datetime(2026, 8, 22, 6, 0, tzinfo=UTC)


def test_a_running_record_is_an_open_run_until_its_ending() -> None:
    running = _record(_STARTED, "running", "a-1")
    assert open_run([]) is None
    assert open_run([running]) == running
    assert open_run([running, _record(_STARTED, "done", "a-1")]) is None


def test_a_run_served_again_after_a_busy_checkout_is_open_until_it_ends_again() -> None:
    """The occurrence is still owed, so its second pass has the same run_id."""
    first = _record(_STARTED, "running", "a-1")
    busy = _record(_STARTED, "skipped", "a-1", reason="checkout_busy", trigger="cron")
    again = _record(_STARTED + timedelta(minutes=5), "running", "a-1")

    assert open_run([first, busy]) is None
    assert open_run([first, busy, again]) == again
    assert open_run([first, busy, again, _record(again.ts, "done", "a-1")]) is None


def test_a_run_is_stale_past_its_limit_and_the_margin() -> None:
    job = _job(timeout_ms=60_000)
    run = _record(_STARTED, "running", "a-1")
    limit = timedelta(minutes=1) + STALE_MARGIN

    assert not is_stale(job, run, now=_STARTED + limit)
    assert is_stale(job, run, now=_STARTED + limit + timedelta(seconds=1))


# -- run limit and tick budget ---------------------------------------------------------

_CHECK = GateCheck(kind="command", command="true", timeout_ms=10_000)


@pytest.mark.parametrize(
    ("job", "limit_ms", "budget_ms"),
    [
        # deadline + reconcile grace; detached, so it holds the tick for nothing.
        (_job(kind="pipeline", deadline_ms=1_000_000), 4_600_000, 0),
        # audit + fix worker; a command audit starts one agent, a skill two.
        (
            _job(kind="audit", audit=AuditSpec(command="true", timeout_ms=40_000)),
            100_000,
            30_000 + 60_000 + 100_000,
        ),
        (
            _job(kind="audit", audit=AuditSpec(skill="s", timeout_ms=40_000)),
            100_000,
            60_000 + 60_000 + 100_000,
        ),
        (
            _job(kind="gated", target="base", checks=(_CHECK,)),
            60_000,
            30_000 + 60_000 + 10_000 + 60_000,
        ),
        # Three workers in one run, each of which may re-run the checks.
        (
            _job(kind="gated", target="pr", checks=(_CHECK,), max_workers_per_tick=3),
            180_000,
            30_000 + 60_000 + 4 * 10_000 + 180_000,
        ),
        (_job(), 60_000, 30_000 + 60_000),
        (
            _job(pick="my_open_prs", max_targets_per_run=2),
            120_000,
            60_000 + 2 * 30_000 + 120_000,
        ),
    ],
    ids=[
        "pipeline",
        "audit-command",
        "audit-skill",
        "gated-base",
        "gated-pr",
        "routine",
        "multi-target",
    ],
)
def test_run_limit_and_tick_budget_per_kind(
    job: Job, limit_ms: int, budget_ms: int
) -> None:
    assert run_limit_ms(job) == limit_ms
    assert tick_budget_ms(job) == budget_ms


# -- the day the clocks go back (issue 116) --------------------------------------------
#
# Europe/Madrid, 2026-10-25: at 01:00Z the clocks go from 03:00 back to 02:00, so 02:00 to
# 02:59 comes twice, first at 00:00Z (+02:00) and again at 01:00Z (+01:00). Times are given
# and compared in UTC: `==` between two Madrid datetimes ignores which pass they are in.


def _utc(hour: int, minute: int, *, day: int = 25) -> datetime:
    return datetime(2026, 10, day, hour, minute, tzinfo=UTC)


def _madrid_job(tmp_path: Path, cron: str, **overrides: Any) -> Job:
    return make_job(tmp_path, cron=cron, timezone="Europe/Madrid", **overrides)


def _patch_ensure_repo(
    monkeypatch: pytest.MonkeyPatch, *failures: Exception | None
) -> None:
    """Each call takes the next of `failures`; with none left, the repo is ready."""
    pending = iter(failures)

    def ensure(job: Job) -> Path:
        failure = next(pending, None)
        if failure is not None:
            raise failure
        return job.repo

    patch_dispatch(monkeypatch, "ensure_repo", ensure)
    monkeypatch.setattr("herdr_routines.runner.ensure_repo", ensure)


def _tick_at(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, job: Job, *times: datetime
) -> list[HistoryRecord]:
    """The job's history after a tick at each of `times`. The first one registers it."""
    monkeypatch.setenv("HERDR_PLUGIN_STATE_DIR", str(tmp_path / "state"))
    history = tmp_path / "state" / "history.jsonl"
    client = FakeClient()
    for now in times:
        run_tick(RoutinesConfig(jobs=(job,)), history, client=client, now=now)  # type: ignore[arg-type]
    return read_job(history, job.name)


def _extras_of_runs(records: list[HistoryRecord]) -> list[dict[str, Any]]:
    return [dict(r.extra or {}) for r in records if r.state == "running"]


@pytest.mark.parametrize(
    ("cron", "runs_at"),
    [
        ("30 2 * * *", ["00:30"]),
        # A range is a set time too, even one that covers the whole hour.
        ("0-59/30 2 * * *", ["00:00", "00:30"]),
        (
            "*/5 * * * *",
            [f"{hour:02}:{minute:02}" for hour in (0, 1) for minute in range(0, 60, 5)],
        ),
        ("*/30 2 * * *", ["00:00", "00:30", "01:00", "01:30"]),
    ],
    ids=["set-time", "range", "wildcard", "wildcard-minute-at-a-set-hour"],
)
def test_ticks_over_the_repeated_hour_run_a_set_time_once_and_a_wildcard_every_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cron: str, runs_at: list[str]
) -> None:
    _patch_ensure_repo(monkeypatch)
    every_minute = [_utc(23, 59, day=24) + timedelta(minutes=m) for m in range(121)]

    records = _tick_at(
        monkeypatch, tmp_path, _madrid_job(tmp_path, cron), *every_minute
    )

    scheduled_for = [
        datetime.fromisoformat(extra["scheduled_for"]).astimezone(UTC)
        for extra in _extras_of_runs(records)
    ]
    assert [at.strftime("%H:%M") for at in scheduled_for] == runs_at


def test_an_hourly_job_back_from_an_outage_runs_the_second_pass_of_the_hour(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_ensure_repo(monkeypatch)
    job = _madrid_job(tmp_path, "0 * * * *", catch_up_minutes=10)

    records = _tick_at(
        monkeypatch,
        tmp_path,
        job,
        _utc(22, 59, day=24),
        _utc(23, 0, day=24),
        _utc(1, 2),
    )

    assert [extra["scheduled_for"] for extra in _extras_of_runs(records)] == [
        "2026-10-25T01:00:00+02:00",
        "2026-10-25T02:00:00+01:00",
    ]
    (passed_over,) = (r.extra or {} for r in records if r.state == "missed")
    assert passed_over.get("reason") == "collapsed_earlier_occurrences"
    assert passed_over.get("skipped_occurrences") == 1


def test_a_retry_is_not_dropped_for_the_second_pass_of_a_set_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_ensure_repo(monkeypatch, RuntimeError("transient dns failure"))
    job = _madrid_job(
        tmp_path,
        "30 2 * * *",
        retry_attempts=2,
        retry_on=("clone_failed", "repo_sync_failed"),
    )

    records = _tick_at(
        monkeypatch, tmp_path, job, _utc(0, 29), _utc(0, 30), _utc(1, 31)
    )

    assert "failed" in [r.state for r in records]
    assert "retry_dropped" not in [(r.extra or {}).get("reason") for r in records]
    assert _extras_of_runs(records)[-1]["attempt"] == 1
    assert records[-1].state == "done"


def test_the_digest_does_not_miss_the_second_pass_of_a_set_time(tmp_path: Path) -> None:
    job = _madrid_job(tmp_path, "30 2 * * *", catch_up_minutes=10)
    history = tmp_path / "history.jsonl"
    append(history, HistoryRecord(ts=_utc(0, 32), job=job.name, state="done"))

    text = digest_now(
        RoutinesConfig(jobs=(job,)),
        history,
        tmp_path / "reports",
        timezone="UTC",
        now=_utc(2, 0),
    )

    assert "a: done at 2026-10-25 00:32 UTC" in text
    assert "missed runs" not in text


def test_scheduled_names_the_next_day_after_the_first_pass_of_a_set_time(
    tmp_path: Path,
) -> None:
    config = RoutinesConfig(jobs=(_madrid_job(tmp_path, "30 2 * * *"),))

    (row,) = build_scheduled_rows(config, tmp_path / "history.jsonl", now=_utc(0, 45))

    assert row.next_fire is not None
    assert row.next_fire.isoformat() == "2026-10-26T02:30:00+01:00"
