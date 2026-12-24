"""How a run that ended elsewhere, or is retried, reads in history (issue 113).

The pipeline's report is written by the real `run_pipeline` and read by the real tick, so
the two halves of that contract are checked against each other.
"""

from collections.abc import Callable
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from herdr_routines.auto_fix import (
    attempt_count_for_event,
    attempt_count_for_pr,
    attempt_count_for_target,
)
from herdr_routines.cli import main
from herdr_routines.config import RoutinesConfig
from herdr_routines.herdr import HerdrCliError
from herdr_routines.history import TERMINAL_STATES, HistoryRecord, read_job
from herdr_routines.reasons import retried_by_default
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
    _pipeline_job,
    _poll_returns,
    _scheduled_retries,
    _states,
    _sync_kind_job,
)
from tests.test_tick import FakeClient, FakePipelineClient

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
    assert [body for _, body, _ in client.notifications] == [reason]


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
