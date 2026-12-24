"""How a run that ended elsewhere, or is retried, reads in history (issue 113).

The pipeline's report is written by the real `run_pipeline` and read by the real tick, so
the two halves of that contract are checked against each other.
"""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import replace
from datetime import timedelta
from functools import partial
from pathlib import Path
from typing import Any

import pytest

from herdr_routines import tick as tick_module
from herdr_routines.auto_fix import (
    attempt_count_for_event,
    attempt_count_for_pr,
    attempt_count_for_target,
)
from herdr_routines.cli import main
from herdr_routines.config import GateCheck, Job, RoutinesConfig
from herdr_routines.herdr import HerdrCliError
from herdr_routines.history import (
    TERMINAL_STATES,
    HistoryExtra,
    HistoryRecord,
    append,
    read_job,
)
from herdr_routines.reasons import retried_by_default
from herdr_routines.repos import CheckoutBusy
from herdr_routines.schedule import open_run
from herdr_routines.tick import run_tick
from tests.dispatch_modules import patch_dispatch
from tests.test_digest import write_config
from tests.test_pipeline_run import (
    SESSION_IDS,
    FakeGh,
    FakeHerdr,
    PipelineFixture,
    _run,
)
from tests.test_retry_acceptance import (
    CRON_AT,
    EVENT_CHECK,
    REGISTER_AT,
    TICK_INTERVAL,
    _event,
    _flaky_ensure_repo,
    _patch_ensure_repo,
    _pipeline_job,
    _poll_returns,
    _scheduled_retries,
    _states,
    _sync_kind_job,
)
from tests.test_tick import FakeClient, FakePipelineClient, make_job, make_pipeline_job

# Past the deadline, the reconcile grace and the stale margin.
PAST_THE_DEADLINE = CRON_AT + timedelta(hours=9)


class _NoAgentStarts(FakeHerdr):
    def agent_start(self, **kwargs: Any) -> None:
        raise HerdrCliError("herdr server down", exit_code=1)


def _wrong_pr_head(tmp_path: Path) -> str:
    gh = FakeGh()
    gh.head_ref = "auto/pipeline-some-other-run"
    fixture = PipelineFixture(tmp_path)
    _run(fixture, gh=gh)
    return fixture.report.read_text()


def _issue_that_cannot_be_flipped(tmp_path: Path) -> str:
    fixture = PipelineFixture(tmp_path, issue_status="blocked")
    _run(fixture)
    return fixture.report.read_text()


def _unreadable_state(tmp_path: Path) -> str:
    fixture = PipelineFixture(tmp_path)
    fixture.state_json.write_text("not json")
    _run(fixture)
    return fixture.report.read_text()


def _no_agent_starts(tmp_path: Path) -> str:
    fixture = PipelineFixture(tmp_path)
    _run(fixture, client=_NoAgentStarts(SESSION_IDS))
    return fixture.report.read_text()


def _reconciled(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    report: str,
    **job_overrides: Any,
) -> tuple[list[HistoryRecord], FakePipelineClient]:
    """What the tick records for a launch that left `report` behind."""
    history_path = tmp_path / "state" / "history.jsonl"
    job, _ = _pipeline_job(tmp_path, monkeypatch, report=report)
    config = RoutinesConfig(jobs=(replace(job, **job_overrides),))
    client = FakePipelineClient()
    for at in (REGISTER_AT, CRON_AT, CRON_AT + TICK_INTERVAL):
        run_tick(config, history_path, client=client, now=at)  # type: ignore[arg-type]
    return read_job(history_path, job.name), client


@pytest.mark.parametrize(
    ("ran", "reason"),
    [
        (_wrong_pr_head, "gate_5_failed"),
        (_issue_that_cannot_be_flipped, "issue_flip_failed"),
        (_unreadable_state, "state_unreadable"),
        (_no_agent_starts, "stage_agent_start_failed"),
    ],
)
def test_the_pipelines_own_reason_reaches_history_and_the_message(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    ran: Callable[[Path], str],
    reason: str,
) -> None:
    (tmp_path / "run").mkdir()
    records, client = _reconciled(tmp_path, monkeypatch, ran(tmp_path / "run"))

    (failed,) = (r for r in records if r.state == "failed")
    assert (failed.extra or {}).get("reason") == reason
    report_path = (failed.extra or {}).get("report")
    assert [body for _, body, _ in client.notifications] == [
        f"{reason}; see {report_path}"
    ]


def test_a_stage_that_cannot_start_does_not_relaunch_the_pipeline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Stages may have pushed by then, so the failure is not the default-retried one that
    a run which never started has."""
    (tmp_path / "run").mkdir()
    records, _ = _reconciled(
        tmp_path,
        monkeypatch,
        _no_agent_starts(tmp_path / "run"),
        retry_on=tuple(sorted(retried_by_default())),
    )

    assert _scheduled_retries(records) == [], _states(records)


def test_a_reason_from_a_later_version_is_recorded_as_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    records, _ = _reconciled(
        tmp_path, monkeypatch, "## Outcome: failed (Flux_Capacitor_Drained)\n"
    )

    (failed,) = (r for r in records if r.state == "failed")
    assert (failed.extra or {}).get("reason") == "Flux_Capacitor_Drained"
    assert _scheduled_retries(records) == []


@pytest.mark.parametrize(
    ("retry_on", "launched"),
    [(("no_report",), 2), (("repo_sync_failed",), 1)],
    ids=["named", "not-named"],
)
def test_a_pipeline_that_left_no_report_is_relaunched_only_if_retry_on_names_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    retry_on: tuple[str, ...],
    launched: int,
) -> None:
    history_path = tmp_path / "state" / "history.jsonl"
    job, launches = _pipeline_job(tmp_path, monkeypatch)
    config = RoutinesConfig(jobs=(replace(job, retry_on=retry_on),))
    client: Any = FakePipelineClient()

    for at in (
        REGISTER_AT,
        CRON_AT,
        PAST_THE_DEADLINE,
        PAST_THE_DEADLINE + TICK_INTERVAL,
    ):
        run_tick(config, history_path, client=client, now=at)

    records = read_job(history_path, job.name)
    assert [(r.extra or {}).get("reason") for r in records if r.state == "failed"] == [
        "no_report"
    ]
    assert len(launches) == launched, _states(records)


def test_the_retry_of_an_event_run_still_names_the_event(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    history_path = tmp_path / "state" / "history.jsonl"
    job = replace(
        _sync_kind_job("routine", tmp_path, monkeypatch),
        cron=None,
        trigger_event=EVENT_CHECK,
    )
    _poll_returns(monkeypatch, [_event("evt-1")])
    patch_dispatch(monkeypatch, "ensure_repo", lambda job: job.repo)
    monkeypatch.setattr(
        "herdr_routines.runner.ensure_repo", _flaky_ensure_repo(fail_times=1)
    )
    config = RoutinesConfig(jobs=(job,))
    client: Any = FakeClient()

    for tick in range(4):
        run_tick(
            config, history_path, client=client, now=REGISTER_AT + tick * TICK_INTERVAL
        )

    records = read_job(history_path, job.name)
    (marker,) = _scheduled_retries(records)
    first, retry = (r for r in records if r.state == "running")
    for row in (marker, retry):
        extra = row.extra or {}
        assert (extra.get("event_id"), extra.get("event_number")) == (
            (first.extra or {}).get("event_id"),
            (first.extra or {}).get("event_number"),
        )
        assert extra.get("event_id") == "evt-1"
    # Without a trigger, a row that names an event reads as progress and ends nothing.
    endings = [
        r for r in records if r.run_id == retry.run_id and r.state in TERMINAL_STATES
    ]
    assert [(r.state, (r.extra or {}).get("trigger")) for r in endings] == [
        ("done", "event")
    ]


# Rows as earlier versions wrote them, byte for byte in shape: no `trigger`, a dirty-worktree
# refusal as `failed`, the review-only dispatch's `review_not_posted`, the pipeline's
# catch-all `orchestrator_failed`, and `report_path` as a key.
_OLD_ROWS = """\
{"ts": "2026-01-01T03:00:00+00:00", "job": "fix", "state": "done", "run_id": "fix-1", "pr_number": 7}
{"ts": "2026-01-02T03:00:00+00:00", "job": "fix", "state": "failed", "run_id": "fix-2", "pr_number": 7, "reason": "worktree_reuse_not_clean"}
{"ts": "2026-01-03T03:00:00+00:00", "job": "events", "state": "failed", "run_id": "events-1", "event_id": "evt-1", "reason": "gate_failed"}
{"ts": "2026-01-04T03:00:00+00:00", "job": "review", "state": "failed", "run_id": "review-1", "target_key": "acme/widgets#7", "reason": "review_not_posted"}
{"ts": "2026-01-05T03:00:00+00:00", "job": "night", "state": "running", "run_id": "night-1"}
{"ts": "2026-01-05T04:00:00+00:00", "job": "night", "state": "failed", "run_id": "night-1", "reason": "orchestrator_failed", "report_path": "/nowhere/night-1.md"}
"""


def test_rows_written_by_earlier_versions_still_read_the_same(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    history_path = state_dir / "history.jsonl"
    history_path.write_text(_OLD_ROWS)
    monkeypatch.setenv("HERDR_PLUGIN_STATE_DIR", str(state_dir))
    config = str(write_config(tmp_path, ["fix", "events", "review", "night"]))

    assert main(["--config", config, "status"]) == 0
    status = [line.split(";")[0] for line in capsys.readouterr().out.splitlines()]
    assert status == [
        "fix: last=failed at 2026-01-02T03:00:00+00:00",
        "events: last=failed at 2026-01-03T03:00:00+00:00",
        "review: last=failed at 2026-01-04T03:00:00+00:00",
        "night: last=failed at 2026-01-05T04:00:00+00:00",
    ]

    assert main(["--config", config, "digest", "--timezone", "UTC"]) == 0
    # The header holds the current time, and what follows the list depends on it.
    assert capsys.readouterr().out.splitlines()[1:5] == [
        "- fix: failed at 2026-01-02 03:00 UTC",
        "- events: failed at 2026-01-03 03:00 UTC",
        "- review: failed at 2026-01-04 03:00 UTC",
        "- night: failed at 2026-01-05 04:00 UTC",
    ]

    assert attempt_count_for_pr(history_path, "fix", 7) == 1
    assert attempt_count_for_event(history_path, "events", "evt-1") == 1
    assert attempt_count_for_target(history_path, "review", "acme/widgets#7") == 1


def _daily_routine(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, **overrides: Any
) -> tuple[RoutinesConfig, Path]:
    """A registered routine job at 05:00 whose agent finishes its work."""
    monkeypatch.setenv("HERDR_PLUGIN_STATE_DIR", str(tmp_path / "state"))
    job = replace(
        _sync_kind_job("routine", tmp_path, monkeypatch),
        **{"retry_attempts": 0, **overrides},
    )
    _patch_ensure_repo(monkeypatch, lambda job: job.repo)
    config = RoutinesConfig(jobs=(job,))
    history_path = tmp_path / "state" / "history.jsonl"
    run_tick(config, history_path, client=FakeClient(), now=REGISTER_AT)  # type: ignore[arg-type]
    return config, history_path


def _boom(*args: Any, **kwargs: Any) -> Any:
    raise RuntimeError("boom")


def test_a_scheduled_run_that_raises_is_closed_and_told(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config, history_path = _daily_routine(tmp_path, monkeypatch)
    patch_dispatch(monkeypatch, "execute_run", _boom)
    client = FakeClient()

    outcome = run_tick(config, history_path, client=client, now=CRON_AT)  # type: ignore[arg-type]

    name = config.jobs[0].name
    records = read_job(history_path, name)
    assert _states(records) == ["registered", "running", "failed"]
    assert records[-1].run_id == records[-2].run_id
    assert outcome.any_job_failed is True
    assert client.notifications == [
        (f"herdr-routines: {name} failed", "unexpected_error", "request")
    ]


def test_an_error_before_any_run_is_told_once_a_day(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Such an error repeats for as long as its cause lasts, here every five minutes."""
    config, history_path = _daily_routine(tmp_path, monkeypatch, cron="*/5 * * * *")

    class _Unanswering(FakeClient):
        def agent_statuses(self) -> dict[str, str]:
            raise RuntimeError("boom")

    client = _Unanswering()
    told = []
    for after in (timedelta(0), timedelta(minutes=5), timedelta(hours=24)):
        run_tick(config, history_path, client=client, now=CRON_AT + after)  # type: ignore[arg-type]
        told.append(len(client.notifications))

    records = read_job(history_path, config.jobs[0].name)
    assert _states(records) == ["registered", "failed", "failed", "failed"]
    assert told == [1, 1, 2]


def test_a_gated_job_that_raises_on_every_run_is_told_once_a_day(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It runs every few minutes. A run that finishes in between starts over."""
    monkeypatch.setenv("HERDR_PLUGIN_STATE_DIR", str(tmp_path / "state"))
    history_path = tmp_path / "state" / "history.jsonl"
    job = make_job(
        tmp_path,
        kind="gated",
        target="base",
        cron="*/5 * * * *",
        checks=(GateCheck(kind="command", command="true"),),
        max_attempts_per_target=3,
    )
    config = RoutinesConfig(jobs=(job,))
    client = FakeClient()

    def broken(job: Job) -> Path:
        # Not one of the errors a flow expects from a sync, so it reaches the tick.
        raise ValueError("boom")

    run_tick(config, history_path, client=client, now=REGISTER_AT)  # type: ignore[arg-type]

    told = []
    for minutes, sync in (
        (0, broken),
        (5, broken),
        (24 * 60, broken),
        (24 * 60 + 5, lambda job: job.repo),
        (24 * 60 + 10, broken),
    ):
        patch_dispatch(monkeypatch, "ensure_repo", sync)
        at = CRON_AT + timedelta(minutes=minutes)
        run_tick(config, history_path, client=client, now=at)  # type: ignore[arg-type]
        told.append(sum(b == "unexpected_error" for _, b, _ in client.notifications))

    assert told == [1, 1, 2, 2, 3]
    raised = [r for r in read_job(history_path, job.name) if r.state == "failed"]
    assert [(r.extra or {}).get("reason") for r in raised] == [
        *["unexpected_error"] * 3,
        # The run that finished: this repo is no git repo.
        "worktree_creation_failed",
        "unexpected_error",
    ]


def test_a_routine_that_raises_on_every_run_is_told_every_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config, history_path = _daily_routine(tmp_path, monkeypatch, cron="*/5 * * * *")
    patch_dispatch(monkeypatch, "execute_run", _boom)
    client = FakeClient()

    for after in (timedelta(0), timedelta(minutes=5)):
        run_tick(config, history_path, client=client, now=CRON_AT + after)  # type: ignore[arg-type]

    assert [body for _, body, _ in client.notifications] == ["unexpected_error"] * 2


@pytest.mark.parametrize(
    ("kind", "told"), [("gated", [1, 1, 2]), ("routine", [1, 2, 3])]
)
def test_only_a_gated_job_is_told_a_failing_sync_once_a_day(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str, told: list[int]
) -> None:
    """The base gate follows the rule of the PR gate. A routine runs rarely enough to
    tell every time."""
    monkeypatch.setenv("HERDR_PLUGIN_STATE_DIR", str(tmp_path / "state"))
    history_path = tmp_path / "state" / "history.jsonl"
    gate: dict[str, Any] = {
        "kind": "gated",
        "target": "base",
        "checks": (GateCheck(kind="command", command="true"),),
        "max_attempts_per_target": 3,
    }
    overrides = gate if kind == "gated" else {}
    job = make_job(tmp_path, cron="*/5 * * * *", **overrides)
    config = RoutinesConfig(jobs=(job,))
    client = FakeClient()

    def no_network(job: Job) -> Path:
        raise RuntimeError("fatal: unable to access the remote")

    patch_dispatch(monkeypatch, "ensure_repo", no_network)
    run_tick(config, history_path, client=client, now=REGISTER_AT)  # type: ignore[arg-type]

    counts = []
    for after in (timedelta(0), timedelta(minutes=5), timedelta(hours=24)):
        run_tick(config, history_path, client=client, now=CRON_AT + after)  # type: ignore[arg-type]
        counts.append(len(client.notifications))

    rows = read_job(history_path, job.name)
    failed = [(r.extra or {}).get("reason") for r in rows if r.state == "failed"]
    # This repo is no git repo, so the sync is a clone.
    assert failed == ["clone_failed"] * 3
    assert counts == told


def test_a_nightly_gated_job_whose_run_comes_early_is_told_on_both_nights(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The tick's timer is accurate to 30 seconds, so two nightly runs can be a little
    less than a day apart."""
    monkeypatch.setenv("HERDR_PLUGIN_STATE_DIR", str(tmp_path / "state"))
    history_path = tmp_path / "state" / "history.jsonl"
    job = make_job(
        tmp_path,
        kind="gated",
        target="base",
        checks=(GateCheck(kind="command", command="true"),),
        max_attempts_per_target=3,
    )
    config = RoutinesConfig(jobs=(job,))
    client = FakeClient()

    def no_network(job: Job) -> Path:
        raise RuntimeError("fatal: unable to access the remote")

    patch_dispatch(monkeypatch, "ensure_repo", no_network)
    run_tick(config, history_path, client=client, now=REGISTER_AT)  # type: ignore[arg-type]

    counts = []
    for at in (CRON_AT + timedelta(seconds=20), CRON_AT + timedelta(days=1)):
        run_tick(config, history_path, client=client, now=at)  # type: ignore[arg-type]
        counts.append(len(client.notifications))

    assert (
        len([r for r in read_job(history_path, job.name) if r.state == "failed"]) == 2
    )
    assert counts == [1, 2]


def test_a_raise_of_a_run_served_again_is_recorded_and_told(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A busy checkout leaves the occurrence owed, so it is dispatched again under the
    same run_id. The first pass's skip did not end the run."""
    config, history_path = _daily_routine(tmp_path, monkeypatch)
    client = FakeClient()

    def busy(*args: Any, **kwargs: Any) -> Any:
        raise CheckoutBusy("held by another dispatch")

    for after, run in enumerate((busy, _boom, _boom)):
        patch_dispatch(monkeypatch, "execute_run", run)
        at = CRON_AT + after * TICK_INTERVAL
        run_tick(config, history_path, client=client, now=at)  # type: ignore[arg-type]

    name = config.jobs[0].name
    records = read_job(history_path, name)
    assert _states(records) == ["registered", "running", "skipped", "running", "failed"]
    assert len({r.run_id for r in records[1:]}) == 1
    assert [body for _, body, _ in client.notifications] == ["unexpected_error"]


def test_a_routines_started_raise_is_not_what_a_later_silence_counts_from(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every raise of a started run is told, so it starts the next streak over."""
    config, history_path = _daily_routine(tmp_path, monkeypatch, cron="*/5 * * * *")
    patch_dispatch(monkeypatch, "execute_run", _boom)

    class _StopsAnswering(FakeClient):
        answers = True

        def agent_statuses(self) -> dict[str, str]:
            if not self.answers:
                raise RuntimeError("boom")
            return super().agent_statuses()

    client = _StopsAnswering()
    run_tick(config, history_path, client=client, now=CRON_AT)  # type: ignore[arg-type]
    client.answers = False
    run_tick(config, history_path, client=client, now=CRON_AT + TICK_INTERVAL)  # type: ignore[arg-type]

    records = read_job(history_path, config.jobs[0].name)
    assert _states(records) == ["registered", "running", "failed", "failed"]
    assert len(client.notifications) == 2


def _fail_lock_releases(monkeypatch: pytest.MonkeyPatch) -> None:
    real = tick_module.job_lock

    @contextmanager
    def failing_release(path: Path, job_name: str) -> Iterator[bool]:
        with real(path, job_name) as acquired:
            yield acquired
        raise OSError("release failed")

    patch_dispatch(monkeypatch, "job_lock", failing_release)


def test_a_lock_that_fails_to_release_after_a_done_run_adds_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config, history_path = _daily_routine(tmp_path, monkeypatch)
    _fail_lock_releases(monkeypatch)
    client = FakeClient()

    run_tick(config, history_path, client=client, now=CRON_AT)  # type: ignore[arg-type]

    name = config.jobs[0].name
    assert _states(read_job(history_path, name)) == ["registered", "running", "done"]
    assert [title for title, _, _ in client.notifications] == [
        f"herdr-routines: {name} done"
    ]


def test_a_lock_that_fails_to_release_after_a_busy_checkout_loses_no_occurrence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config, history_path = _daily_routine(tmp_path, monkeypatch)
    _fail_lock_releases(monkeypatch)
    client = FakeClient()

    def busy(*args: Any, **kwargs: Any) -> Any:
        raise CheckoutBusy("held by another dispatch")

    with monkeypatch.context() as first_pass:
        patch_dispatch(first_pass, "execute_run", busy)
        run_tick(config, history_path, client=client, now=CRON_AT)  # type: ignore[arg-type]
    assert client.notifications == []

    run_tick(config, history_path, client=client, now=CRON_AT + TICK_INTERVAL)  # type: ignore[arg-type]

    name = config.jobs[0].name
    states = _states(read_job(history_path, name))
    assert states == ["registered", "running", "skipped", "running", "done"]


def test_a_pipeline_launch_stays_open_when_the_lock_then_fails_to_release(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its unit is running and may end well, so nothing is said yet."""
    history_path = tmp_path / "state" / "history.jsonl"
    job, _ = _pipeline_job(tmp_path, monkeypatch, report="## Outcome: ok\n")
    config = RoutinesConfig(jobs=(job,))
    client = FakePipelineClient()
    run_tick(config, history_path, client=client, now=REGISTER_AT)  # type: ignore[arg-type]
    _fail_lock_releases(monkeypatch)

    outcome = run_tick(config, history_path, client=client, now=CRON_AT)  # type: ignore[arg-type]

    records = read_job(history_path, job.name)
    assert _states(records) == ["registered", "running"]
    assert open_run(records) == records[-1]
    assert outcome.any_job_failed is True
    assert client.notifications == []


def test_a_message_that_cannot_be_sent_changes_nothing_else(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config, history_path = _daily_routine(tmp_path, monkeypatch)

    class _NoNotifications(FakeClient):
        def notification_show(self, title, *, body=None, sound="none"):
            raise RuntimeError("no notification daemon")

    outcome = run_tick(config, history_path, client=_NoNotifications(), now=CRON_AT)  # type: ignore[arg-type]

    records = read_job(history_path, config.jobs[0].name)
    assert _states(records) == ["registered", "running", "done"]
    assert outcome.any_job_failed is False


def test_a_stale_run_is_told_when_the_tick_closes_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config, history_path = _daily_routine(tmp_path, monkeypatch)
    name = config.jobs[0].name
    append(
        history_path,
        HistoryRecord(ts=CRON_AT, job=name, state="running", run_id="lost"),
    )
    client = FakeClient()

    run_tick(config, history_path, client=client, now=PAST_THE_DEADLINE)  # type: ignore[arg-type]

    last = read_job(history_path, name)[-1]
    assert (last.state, last.run_id) == ("interrupted_unknown", "lost")
    assert client.notifications == [
        (f"herdr-routines: {name} failed", "stale_running_record", "request")
    ]


def test_a_run_served_again_and_then_killed_is_closed_and_told(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A busy checkout ended its first pass; the second one has the same run_id."""
    config, history_path = _daily_routine(tmp_path, monkeypatch)
    name = config.jobs[0].name
    row = partial(HistoryRecord, job=name, run_id="lost")
    busy = HistoryExtra(reason="checkout_busy", trigger="cron")
    append(history_path, row(ts=CRON_AT, state="running"))
    append(history_path, row(ts=CRON_AT, state="skipped", extra=busy))
    append(history_path, row(ts=CRON_AT + TICK_INTERVAL, state="running"))
    client = FakeClient()

    run_tick(config, history_path, client=client, now=PAST_THE_DEADLINE)  # type: ignore[arg-type]

    last = read_job(history_path, name)[-1]
    assert (last.state, last.run_id) == ("interrupted_unknown", "lost")
    assert [body for _, body, _ in client.notifications] == ["stale_running_record"]


def test_a_killed_rerun_of_an_old_run_is_closed_as_what_started_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`run --run-id` can name a run that cron started and that has ended."""
    config, history_path = _daily_routine(tmp_path, monkeypatch)
    name = config.jobs[0].name
    run_tick(config, history_path, client=FakeClient(), now=CRON_AT)  # type: ignore[arg-type]
    rerun = HistoryRecord(
        ts=CRON_AT + TICK_INTERVAL,
        job=name,
        state="running",
        run_id=read_job(history_path, name)[-1].run_id,
        extra=HistoryExtra(trigger="manual"),
    )
    append(history_path, rerun)

    run_tick(config, history_path, client=FakeClient(), now=PAST_THE_DEADLINE)  # type: ignore[arg-type]

    last = read_job(history_path, name)[-1]
    assert (last.state, last.run_id) == ("interrupted_unknown", rerun.run_id)
    assert (last.extra or {})["trigger"] == "manual"


def test_a_fallback_that_finds_the_checkout_busy_ends_its_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first attempt has used up the occurrence, so the fallback is not put off: the
    run failed on the quota wall."""
    config, history_path = _daily_routine(
        tmp_path,
        monkeypatch,
        agent_kind="opencode",
        model="primary-model",
        fallback_model="fallback-model",
        retry_attempts=1,
        retry_on=("quota_exhausted",),
    )
    name = config.jobs[0].name
    syncs = iter([False, True])

    def busy_the_second_time(job: Job) -> Path:
        if next(syncs):
            raise CheckoutBusy("held by another dispatch")
        return job.repo

    _patch_ensure_repo(monkeypatch, busy_the_second_time)
    client = FakeClient(settle_status="idle", quota_exhausted_for_model="primary-model")

    run_tick(config, history_path, client=client, now=CRON_AT)  # type: ignore[arg-type]

    records = read_job(history_path, name)
    assert _states(records) == [
        "registered",
        "running",
        "failed",
        "running",
        "failed",
        "scheduled",
    ]
    fallback = records[4]
    assert open_run(records) is None
    assert fallback.run_id == records[3].run_id
    assert (fallback.extra or {})["reason"] == "quota_exhausted"
    assert "held by another dispatch" in str((fallback.extra or {})["error"])
    assert (records[5].extra or {})["retry_of"] == fallback.run_id
    assert client.notifications == [
        (f"herdr-routines: {name} failed", "quota_exhausted", "request")
    ]


def test_a_disabled_job_whose_history_cannot_be_read_stops_no_other_job(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config, history_path = _daily_routine(tmp_path, monkeypatch)
    nightly = replace(make_pipeline_job(tmp_path), enabled=False)
    config = replace(config, jobs=(nightly, *config.jobs))

    def unreadable(path: Path, job_name: str) -> list[HistoryRecord]:
        if job_name == nightly.name:
            raise ValueError("boom")
        return read_job(path, job_name)

    patch_dispatch(monkeypatch, "read_job", unreadable)

    outcome = run_tick(config, history_path, client=FakeClient(), now=CRON_AT)  # type: ignore[arg-type]

    assert outcome.summaries == (
        "nightly-pipeline: failed (unexpected_error)",
        "retry-routine: done",
    )


def test_a_gated_event_poll_that_raises_every_tick_is_told_once_a_day(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each poll is a dispatch with a run_id of its own, and no `running` row: a run
    nobody asked for, repeating for as long as its cause lasts."""
    monkeypatch.setenv("HERDR_PLUGIN_STATE_DIR", str(tmp_path / "state"))
    history_path = tmp_path / "state" / "history.jsonl"
    job = make_job(
        tmp_path,
        kind="gated",
        checks=(EVENT_CHECK,),
        max_workers_per_tick=1,
        max_attempts_per_target=3,
    )
    config = RoutinesConfig(jobs=(job,))

    def broken(job: Job) -> Path:
        # Not one of the errors a flow expects from a sync, so it reaches the tick.
        raise ValueError("boom")

    patch_dispatch(monkeypatch, "ensure_repo", broken)
    client = FakeClient()

    told = []
    for at in (REGISTER_AT, CRON_AT, CRON_AT + TICK_INTERVAL, CRON_AT + timedelta(1)):
        run_tick(config, history_path, client=client, now=at)  # type: ignore[arg-type]
        told.append(len(client.notifications))

    records = read_job(history_path, job.name)
    assert _states(records) == ["registered", "failed", "failed", "failed"]
    assert [(r.extra or {}).get("reason") for r in records[1:]] == [
        "unexpected_error"
    ] * 3
    assert told == [0, 1, 1, 2]


def test_a_base_gates_final_row_names_what_triggered_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HERDR_PLUGIN_STATE_DIR", str(tmp_path / "state"))
    history_path = tmp_path / "state" / "history.jsonl"
    job = make_job(
        tmp_path,
        kind="gated",
        target="base",
        checks=(GateCheck(kind="command", command="true"),),
        max_attempts_per_target=3,
    )
    config = RoutinesConfig(jobs=(job,))
    patch_dispatch(monkeypatch, "ensure_repo", lambda job: job.repo)
    run_tick(
        config,
        history_path,
        client=FakeClient(),  # type: ignore[arg-type]
        now=REGISTER_AT,
    )

    # `tmp_path` is no git repository, so the run ends at the gate's worktree.
    run_tick(
        config,
        history_path,
        client=FakeClient(),  # type: ignore[arg-type]
        now=CRON_AT,
    )

    final = read_job(history_path, job.name)[-1]
    assert (final.state, (final.extra or {}).get("trigger")) == ("failed", "cron")
