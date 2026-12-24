"""A run that writes a row per PR, target or event stays open until its own ending (issue
112). Driven through the tick, `status` and the digest."""

from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from herdr_routines import cli
from herdr_routines.config import Job, RoutinesConfig, TmpHygieneConfig
from herdr_routines.digest import digest_now
from herdr_routines.history import (
    STALE_MARGIN,
    HistoryRecord,
    HistoryState,
    append,
    read_job,
)
from herdr_routines.tick import run_tick
from tests.dispatch_modules import patch_dispatch
from tests.test_fix_worker_verify import (
    PR_NUMBER,
    FakeGh,
    FakeWorkerClient,
    World,
    _job,
)
from tests.test_review_migration import _load_world_job, _tick_world, _widgets_prs
from tests.test_review_migration import _world as _review_world

RUN_ID = "babysit-prs-20260101T030000Z"
_TIMEOUT_MS = 30 * 60 * 1000


def _serve(monkeypatch: pytest.MonkeyPatch, job: Job) -> None:
    monkeypatch.setattr(
        cli, "_load_config_or_exit", lambda args: RoutinesConfig(jobs=(job,))
    )


def _status(capsys: pytest.CaptureFixture[str]) -> str:
    capsys.readouterr()
    assert cli.main(["status"]) == 0
    return capsys.readouterr().out.strip()


def _row(
    path: Path,
    ts: datetime,
    state: HistoryState,
    *,
    run_id: str | None = RUN_ID,
    **extra: Any,
) -> None:
    append(
        path,
        HistoryRecord(
            ts=ts, job="babysit-prs", state=state, run_id=run_id, extra=extra or None
        ),
    )


def _seeded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, started_ago: timedelta
) -> tuple[Job, Path, datetime]:
    """A PR-gate job of three 30 minute workers with a run that started `started_ago`."""
    monkeypatch.setenv("HERDR_PLUGIN_STATE_DIR", str(tmp_path / "state"))
    job = replace(
        _job(tmp_path), cron="* * * * *", catch_up_minutes=0, timeout_ms=_TIMEOUT_MS
    )
    _serve(monkeypatch, job)
    history = tmp_path / "state" / "history.jsonl"
    started = datetime.now(UTC) - started_ago
    _row(history, started - timedelta(hours=1), "registered", run_id=None)
    _row(history, started, "running", trigger="cron")
    return job, history, started


def test_status_says_running_while_the_second_pr_worker_runs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    client = FakeWorkerClient()
    world = World(
        tmp_path, monkeypatch, gh=FakeGh(numbers=(201, PR_NUMBER)), client=client
    )
    _serve(monkeypatch, world.job)
    seen: list[str] = []
    client.on_prompt = lambda cwd: seen.append(_status(capsys))

    world.tick()

    assert len(seen) == 2
    assert seen[1].endswith("; running"), seen[1]
    assert not _status(capsys).endswith("; running")


def test_status_says_running_while_the_second_review_target_runs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    world = _review_world(
        tmp_path,
        monkeypatch,
        prs=_widgets_prs(1, 2),
        job_yaml="max_targets_per_run: 2\n",
    )
    job = replace(_load_world_job(world), cron="* * * * *")
    _serve(monkeypatch, job)
    # Ticked at the real time, the clock `status` reads.
    now = datetime.now(UTC)
    world.history.unlink()
    append(
        world.history,
        HistoryRecord(ts=now - timedelta(hours=1), job=job.name, state="registered"),
    )
    seen: list[str] = []
    agent: Callable[[str], None] = world.client.on_prompt

    def look(text: str) -> None:
        seen.append(_status(capsys))
        agent(text)

    world.client.on_prompt = look

    run_tick(
        RoutinesConfig(jobs=(job,), tmp_hygiene=TmpHygieneConfig(enabled=False)),
        world.history,
        client=world.client,  # type: ignore[arg-type]
        now=now,
    )

    assert len(seen) == 2
    assert seen[1].endswith("; running"), seen[1]
    assert not _status(capsys).endswith("; running")


@pytest.mark.parametrize(
    ("workers_elapsed", "running"), [(1, True), (3, False)], ids=["inside", "past"]
)
def test_a_pr_gate_run_is_open_for_as_long_as_all_its_workers_may_take(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    workers_elapsed: int,
    running: bool,
) -> None:
    age = (
        timedelta(milliseconds=workers_elapsed * _TIMEOUT_MS)
        + STALE_MARGIN
        + timedelta(minutes=1)
    )
    job, history, started = _seeded(tmp_path, monkeypatch, started_ago=age)
    _row(history, started, "done", pr_number=201)

    assert _status(capsys).endswith("; running") is running
    # The per-PR row consumed the occurrences up to the start, and none after it.
    digest = digest_now(
        RoutinesConfig(jobs=(job,)), history, tmp_path / "reports", timezone="UTC"
    )
    assert ("missed runs" in digest) is not running


def _fan_out_in_flight(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[World, list[HistoryRecord]]:
    """A PR-gate run that has written its first per-PR row and not its own ending."""
    patch_dispatch(monkeypatch, "system_boot_epoch", lambda: None)
    world = World(tmp_path, monkeypatch, gh=FakeGh(), client=FakeWorkerClient())
    started = world.t0 + timedelta(minutes=1)
    _row(world.history_path, started, "running", trigger="cron")
    _row(world.history_path, started, "done", pr_number=201)
    return world, world.records()


def test_a_tick_during_a_fan_out_skips_and_writes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world, before = _fan_out_in_flight(tmp_path, monkeypatch)

    world.tick(after_minutes=3)

    assert world.summary == "babysit-prs: skipped (already running)"
    assert world.records() == before


def test_a_fan_out_killed_after_its_first_row_is_closed_once_past_the_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world, _ = _fan_out_in_flight(tmp_path, monkeypatch)

    world.tick(after_minutes=20)
    world.tick()

    closed = [r for r in world.records() if r.state == "interrupted_unknown"]
    assert [r.run_id for r in closed] == [RUN_ID]


def test_a_fan_out_that_raises_is_closed_by_one_failed_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _review_world(
        tmp_path,
        monkeypatch,
        prs=_widgets_prs(1, 2),
        job_yaml="max_targets_per_run: 2\n",
    )
    job = _load_world_job(world)
    tab_create = world.client.tab_create
    tabs: list[object] = []

    def die_on_the_second(*, cwd: Any, label: Any = None) -> str:
        tabs.append(cwd)
        if len(tabs) == 2:
            raise ValueError("boom")
        return tab_create(cwd=cwd, label=label)

    monkeypatch.setattr(world.client, "tab_create", die_on_the_second)

    _tick_world(world, job)

    records = read_job(world.history, job.name)
    run_id = next(r.run_id for r in records if r.state == "running")
    failed = [r for r in records if r.state == "failed"]
    assert [r.run_id for r in failed] == [run_id]
    assert (failed[0].extra or {})["reason"] == "unexpected_error"


@pytest.mark.parametrize(
    ("rows", "running"),
    [
        ([("done", {"event_id": "evt-1"})], True),
        ([("done", {"event_id": "evt-1"}), ("done", {"gate": "passed"})], False),
        ([("failed", {"event_id": "evt-1", "trigger": "manual"})], False),
        # Rows written by older versions: an aggregate without `gate`.
        ([("done", {"pr_number": 201}), ("done", {"dispatched": 1})], False),
    ],
    ids=["per-event-row", "aggregate", "ending-with-event-and-trigger", "old-rows"],
)
def test_only_a_runs_own_ending_closes_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    rows: list[tuple[HistoryState, dict[str, Any]]],
    running: bool,
) -> None:
    _, history, started = _seeded(
        tmp_path, monkeypatch, started_ago=timedelta(minutes=1)
    )
    for state, extra in rows:
        _row(history, started, state, **extra)

    assert _status(capsys).endswith("; running") is running
