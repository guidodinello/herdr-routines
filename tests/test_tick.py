"""Tests for tick.py's live-agent safety net (see docs/plan-v1.md §4) and for run_tick's
TickOutcome.any_job_failed — what `_cmd_tick` (cli.py) maps to the process exit code."""

import json
import os
import subprocess
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from herdr_routines import cli, pipeline_watchdog
from herdr_routines import tick as tick_module
from herdr_routines.agent_run import DEFAULT_FAILURE_MARKERS
from herdr_routines.auto_fix import GithubEvent, attempt_count_for_pr
from herdr_routines.config import (
    PIPELINE_CATCH_UP_MINUTES,
    GateCheck,
    Job,
    Retention,
    RoutinesConfig,
)
from herdr_routines.config_file import load_config_dir
from herdr_routines.dispatch_common import (
    Occurrence,
    _is_job_agent,
    _live_agent_exists,
    _reap_agents_of_rebooted_run,
    _WorkerFailed,
    _WorkerResult,
    _WorkerSettled,
)
from herdr_routines.github import AuthoredText, PullRequestDetail, RealGhClient
from herdr_routines.herdr import HerdrCliError, PromptWatchdogKilled
from herdr_routines.history import (
    TRIGGER_MANUAL,
    HistoryExtra,
    HistoryRecord,
    append,
    default_reports_dir,
    read_job,
    rolled_history_paths,
    rolled_path,
)
from herdr_routines.pipeline_flow import _classify_pipeline_outcome
from herdr_routines.runner import (
    make_run_id,
)
from herdr_routines.schedule import open_run, tick_budget_ms
from herdr_routines.self_update import pipeline_run_open
from herdr_routines.tick import DispatchOutcome, _process_pipeline_job, run_tick
from tests.dispatch_modules import patch_dispatch
from tests.fake_github import FakeGitHub, check, feedback, pr
from tests.gh_wire import GhWire, wire_pr


@pytest.fixture(autouse=True)
def _stub_ensure_repo(monkeypatch: pytest.MonkeyPatch) -> None:
    """Dispatch/scheduling tests in this file don't exercise repo-sync behavior (that's
    test_repos.py's job) and mostly point `job.repo` at a bare tmp_path that isn't a real
    git checkout — stub ensure_repo so it's not called for real. Tests that specifically
    verify the ensure_repo-in-dispatch gate (e.g. test_repo_url_tick_runner_gate) override
    this with their own monkeypatch.setattr."""
    patch_dispatch(monkeypatch, "ensure_repo", lambda job: job.repo)
    monkeypatch.setattr("herdr_routines.runner.ensure_repo", lambda job: job.repo)


@pytest.fixture(autouse=True)
def _pipeline_unit_not_active(monkeypatch: pytest.MonkeyPatch) -> None:
    """Default the guard's systemd probe to "unit is gone", so tests never shell out to the
    host's real systemctl (absent on macOS, no user bus on CI: it would read as "can't
    tell" and block every stalled run). Tests of the liveness tie-breaker override it."""
    patch_dispatch(monkeypatch, "pipeline_unit_active", lambda run_id: False)


@pytest.fixture(autouse=True)
def _isolate_pipeline_worktrees_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Point `tick`'s worktrees root at this test's tmp_path.

    Issue 056's overlap guard reads `pipeline_watchdog.find_inflight_runs` to decide
    whether a run is already going, and that enumerates
    `~/.herdr/worktrees/herdr-routines/auto-pipeline-*/state.json`. Before that, nothing in
    tick's dispatch path touched the filesystem outside the state dir, so tests here ran
    green while reading the real `$HOME` — and would start failing on any developer
    machine that happened to have a pipeline run in flight.

    Redirected per-test rather than by `monkeypatch.setenv("HOME", ...)`: the root is a
    function of `Path.home()` captured at call time, and pinning it directly is what makes
    the path a test can compute without duplicating HOME's layout rules."""
    patch_dispatch(
        monkeypatch,
        "default_worktrees_root",
        lambda *args, **kwargs: (
            tmp_path / "home" / ".herdr" / "worktrees" / "herdr-routines"
        ),
    )


def make_job(tmp_path: Path, **overrides: Any) -> Job:
    # Built directly, then `replace`d: a defaults dict splatted into Job() widens to
    # dict[str, object] and fails the typecheck gate on every field.
    job = Job(
        name="a",
        enabled=True,
        cron="* * * * *",
        repo=tmp_path,
        workspace="root",
        base="main",
        agent_kind="claude",
        model=None,
        prompt="report to $ROUTINE_REPORT",
        timeout_ms=5_000,
        start_timeout_ms=30_000,
        catch_up_minutes=120,
        timezone="UTC",
        on_missed="log",
    )
    return replace(job, **overrides)


class FakeStatusClient:
    def __init__(
        self, statuses: dict[str, str] | None = None, *, raise_error: bool = False
    ):
        self._statuses = statuses or {}
        self._raise_error = raise_error

    def agent_statuses(self) -> dict[str, str]:
        if self._raise_error:
            raise HerdrCliError("server unreachable", exit_code=1)
        return self._statuses


def test_finished_agent_is_not_live(tmp_path: Path) -> None:
    """Regression: a settled (idle/done) agent stays registered under `agent list` forever
    until its tab is closed. Treating mere presence as "live" would permanently skip every
    later tick for a recurring root-mode job. See docs/plan-v1.md §4."""
    job = make_job(tmp_path)
    client = FakeStatusClient({job.agent_name: "idle"})
    assert _live_agent_exists(client, job) is False  # type: ignore[arg-type]


def test_done_agent_is_not_live(tmp_path: Path) -> None:
    job = make_job(tmp_path)
    client = FakeStatusClient({job.agent_name: "done"})
    assert _live_agent_exists(client, job) is False  # type: ignore[arg-type]


def test_working_agent_is_live(tmp_path: Path) -> None:
    job = make_job(tmp_path)
    client = FakeStatusClient({job.agent_name: "working"})
    assert _live_agent_exists(client, job) is True  # type: ignore[arg-type]


def test_blocked_agent_is_not_live(tmp_path: Path) -> None:
    """Regression: `blocked` (waiting on a human) is just as sticky as idle/done under an
    unattended cron job — nothing in herdr-routines answers the prompt, so treating it as
    "live" would reproduce the same skip-forever bug via a different agent_status."""
    job = make_job(tmp_path)
    client = FakeStatusClient({job.agent_name: "blocked"})
    assert _live_agent_exists(client, job) is False  # type: ignore[arg-type]


def test_unregistered_agent_is_not_live(tmp_path: Path) -> None:
    job = make_job(tmp_path)
    client = FakeStatusClient({})
    assert _live_agent_exists(client, job) is False  # type: ignore[arg-type]


def test_other_jobs_agents_do_not_affect_this_job(tmp_path: Path) -> None:
    job = make_job(tmp_path, name="a")
    client = FakeStatusClient({"rt-other-job": "working"})
    assert _live_agent_exists(client, job) is False  # type: ignore[arg-type]


def test_herdr_cli_error_fails_open(tmp_path: Path) -> None:
    """The history/flock check is the primary overlap guard; a server-unreachable error here
    must not block the job from being evaluated."""
    job = make_job(tmp_path)
    client = FakeStatusClient(raise_error=True)
    assert _live_agent_exists(client, job) is False  # type: ignore[arg-type]


class FakeFullClient:
    """Enough of HerdrClient for run_tick to complete a job end-to-end. Tracks each agent's
    status the way herdr actually does: `agent_start` registers it as "working", and it stays
    registered at its settled status (default "idle") after the prompt completes — it is never
    removed just because the run finished, only when a tab is closed (which nothing here does).
    """

    def __init__(self, *, settle_status: str = "idle") -> None:
        self._settle_status = settle_status
        self._registered: dict[str, str] = {}
        self.notifications: list[tuple[str, str | None, str]] = []

    def tab_create(self, *, cwd, label=None):
        return "w1:p1"

    def worktree_create(self, *, cwd, branch, base, label=None):
        return "w1:p1"

    def agent_start(
        self, *, name, kind, pane_id, start_timeout_ms, model=None, session_id=None
    ):
        self._registered[name] = "working"

    def agent_interactive_ready(self, target):
        return True

    def settled_agent_pane(self, name):
        return None

    def pane_close(self, pane_id):
        pass

    def agent_prompt_wait(self, *, target, text, timeout_ms):
        self._registered[target] = self._settle_status
        # `text` is the prompt with $ROUTINE_REPORT already substituted to a real path (see
        # runner.execute_run) — write the report so the run doesn't fail with "no_report".
        Path(text.rsplit(maxsplit=1)[-1]).write_text("# ok\n")
        return self._settle_status

    def agent_prompt_wait_with_watchdog(
        self, *, target, text, timeout_ms, poll_interval_s=30.0, on_poll=None
    ):
        return self.agent_prompt_wait(target=target, text=text, timeout_ms=timeout_ms)

    def agent_read_visible(self, target, *, lines=200):
        return ""

    def agent_statuses(self) -> dict[str, str]:
        return dict(self._registered)

    def notification_show(self, title, *, body=None, sound="none"):
        self.notifications.append((title, body, sound))


def test_recurring_root_job_is_not_skipped_after_its_agent_settles(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """End-to-end regression for the bug this module fixes: a workspace:root job whose agent
    settled to idle/done on a prior run must be schedulable again on its next due occurrence,
    not skipped forever as "agent already live". Runs three ticks a minute apart against
    run_tick itself (not just the _live_agent_exists unit), matching the reported symptom."""
    monkeypatch.setenv("HERDR_PLUGIN_STATE_DIR", str(tmp_path / "state"))
    history_path = tmp_path / "state" / "history.jsonl"
    job = make_job(tmp_path)
    config = RoutinesConfig(jobs=(job,))
    client = FakeFullClient(settle_status="idle")

    # The terminal history record's own timestamp is real wall-clock time (tick.py writes
    # datetime.now(UTC), not the injected `now`), so `now` here is anchored to the real clock
    # rather than an arbitrary fixed date to keep the schedule's (since, now] window sane.
    t0 = datetime.now(UTC).replace(microsecond=0)
    outcome1 = run_tick(config, history_path, client=client, now=t0)  # type: ignore[arg-type]
    assert outcome1.summaries == ("a: registered",)

    t1 = t0 + timedelta(minutes=1)
    outcome2 = run_tick(config, history_path, client=client, now=t1)  # type: ignore[arg-type]
    assert outcome2.summaries == ("a: done",)
    # Confirms the fixture matches reality: the agent stays registered (idle) after finishing.
    assert client.agent_statuses() == {job.agent_name: "idle"}

    t2 = t0 + timedelta(minutes=2)
    outcome3 = run_tick(config, history_path, client=client, now=t2)  # type: ignore[arg-type]
    assert outcome3.summaries == ("a: done",)


class FakeClient:
    """Enough of HerdrClient for a job to actually be attempted. `fail_at`, if set, raises a
    HerdrCliError from that call — simulating the herdr server dying mid-run (the scenario
    verified 3x on the Pi that this module's fix makes visible to systemd)."""

    def __init__(
        self,
        *,
        fail_at: str | None = None,
        settle_status: str = "idle",
        quota_exhausted_for_model: str | None = None,
    ) -> None:
        self.fail_at = fail_at
        self.settle_status = settle_status
        # Simulates a provider's free-tier quota wall: any run started with this model raises
        # PromptWatchdogKilled (the same path runner.py hits on a real "Free usage exceeded"
        # screen match), while any other model (e.g. a job's fallback_model) succeeds normally.
        self.quota_exhausted_for_model = quota_exhausted_for_model
        self._last_model: str | None = None
        self._worktree_branches: set[str] = set()
        self.notifications: list[tuple[str, str | None, str]] = []

    def _maybe_raise(self, call: str) -> None:
        if self.fail_at == call:
            raise HerdrCliError(f"{call} boom", exit_code=1)

    def tab_create(self, *, cwd, label=None):
        self._maybe_raise("tab_create")
        return "w1:p1"

    def worktree_create(self, *, cwd, branch, base, label=None):
        self._maybe_raise("worktree_create")
        # Mirrors real `git worktree add` on a branch that already has a checkout: a fallback
        # retry reusing the primary attempt's branch name must fail here, the same way it would
        # against a real repo (PR #65 review finding).
        if branch in self._worktree_branches:
            raise HerdrCliError(f"branch {branch!r} already checked out", exit_code=1)
        self._worktree_branches.add(branch)
        return "w1:p1"

    def agent_start(
        self, *, name, kind, pane_id, start_timeout_ms, model=None, session_id=None
    ):
        self._maybe_raise("agent_start")
        self._last_model = model

    def agent_interactive_ready(self, target):
        self._maybe_raise("agent_interactive_ready")
        return True

    def settled_agent_pane(self, name):
        self._maybe_raise("settled_agent_pane")

    def pane_close(self, pane_id):
        pass

    def agent_prompt_wait(self, *, target, text, timeout_ms):
        self._maybe_raise("agent_prompt_wait")
        Path(text.rsplit(maxsplit=1)[-1]).write_text("# ok\n")
        return self.settle_status

    def agent_prompt_wait_with_watchdog(
        self, *, target, text, timeout_ms, poll_interval_s=30.0, on_poll=None
    ):
        if (
            self.quota_exhausted_for_model is not None
            and self._last_model == self.quota_exhausted_for_model
        ):
            raise PromptWatchdogKilled(
                "quota modal wedge",
                marker="Free usage exceeded",
                screen_text="Free usage exceeded",
            )
        return self.agent_prompt_wait(target=target, text=text, timeout_ms=timeout_ms)

    def agent_read_visible(self, target, *, lines=200):
        return ""

    def agent_statuses(self) -> dict[str, str]:
        return {}

    def notification_show(self, title, *, body=None, sound="none"):
        self.notifications.append((title, body, sound))


class SettledQuotaScreenClient(FakeClient):
    """Issue 091's real terminal shape: the primary model settles idle with the opencode 2
    quota screen (only visible after the wait) and writes no report, while any other model
    succeeds. The settle-time scan is what must classify the primary as quota_exhausted so
    routine_flow can retry it on the fallback model."""

    def __init__(self, *, quota_model: str, screen: str, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.quota_model = quota_model
        self.screen = screen

    def agent_prompt_wait(self, *, target, text, timeout_ms):
        self._maybe_raise("agent_prompt_wait")
        if self._last_model == self.quota_model:
            return self.settle_status  # exhausted: no report
        Path(text.rsplit(maxsplit=1)[-1]).write_text("# ok\n")
        return self.settle_status

    def agent_read_visible(self, target, *, lines=200):
        if self._last_model == self.quota_model:
            return self.screen
        return ""


def test_no_failure_when_nothing_is_due(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HERDR_PLUGIN_STATE_DIR", str(tmp_path / "state"))
    history_path = tmp_path / "state" / "history.jsonl"
    job = make_job(tmp_path, cron="0 3 * * *")  # not due at the fixed `now` below
    config = RoutinesConfig(jobs=(job,))
    client = FakeClient()
    now = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)

    outcome = run_tick(config, history_path, client=client, now=now)  # type: ignore[arg-type]

    assert outcome.summaries == ("a: registered",)
    assert outcome.any_job_failed is False


def test_no_failure_for_a_successful_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HERDR_PLUGIN_STATE_DIR", str(tmp_path / "state"))
    history_path = tmp_path / "state" / "history.jsonl"
    job = make_job(tmp_path)
    config = RoutinesConfig(jobs=(job,))
    client = FakeClient(settle_status="idle")

    t0 = datetime.now(UTC).replace(microsecond=0)
    run_tick(config, history_path, client=client, now=t0)  # type: ignore[arg-type] # registers
    t1 = t0 + timedelta(minutes=1)
    outcome = run_tick(config, history_path, client=client, now=t1)  # type: ignore[arg-type]

    assert outcome.summaries == ("a: done",)
    assert outcome.any_job_failed is False


def test_fallback_model_retried_once_after_quota_exhausted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A job with `fallback_model` set gets one automatic retry, under a fresh run_id, when
    the primary model's run fails with reason quota_exhausted — the scenario this feature
    exists for: the Pi's opencode free-tier pool exhausted, OpenRouter still has quota."""
    monkeypatch.setenv("HERDR_PLUGIN_STATE_DIR", str(tmp_path / "state"))
    history_path = tmp_path / "state" / "history.jsonl"
    job = make_job(
        tmp_path,
        agent_kind="opencode",
        model="opencode/muse-spark-1.2-contributor-free",
        fallback_model="openrouter/free",
    )
    config = RoutinesConfig(jobs=(job,))
    client = FakeClient(
        settle_status="idle",
        quota_exhausted_for_model="opencode/muse-spark-1.2-contributor-free",
    )

    t0 = datetime.now(UTC).replace(microsecond=0)
    run_tick(config, history_path, client=client, now=t0)  # type: ignore[arg-type] # registers
    t1 = t0 + timedelta(minutes=1)
    outcome = run_tick(config, history_path, client=client, now=t1)  # type: ignore[arg-type]

    assert outcome.summaries == ("a: done",)
    assert outcome.any_job_failed is False

    records = read_job(history_path, job.name)
    run_records = [r for r in records if r.run_id is not None]
    # primary "running" + primary "failed" (quota_exhausted) + fallback "running" + fallback "done"
    assert [r.state for r in run_records] == ["running", "failed", "running", "done"]
    primary_run, primary_failed, fallback_running, fallback_done = run_records
    assert primary_failed.extra is not None
    assert primary_failed.extra["reason"] == "quota_exhausted"
    assert fallback_running.extra is not None
    assert fallback_running.extra["reason"] == "fallback_retry"
    assert fallback_running.extra["primary_run_id"] == primary_run.run_id
    assert fallback_done.run_id == fallback_running.run_id != primary_run.run_id


def test_fallback_model_retried_after_settled_quota_screen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Issue 091's terminal shape now reaches routine_flow's same-tick recovery: the primary
    settles idle with `Error: Free usage exceeded, subscribe to Go` on screen and no report,
    the settle-time scan records quota_exhausted, and the job re-runs on fallback_model."""
    monkeypatch.setenv("HERDR_PLUGIN_STATE_DIR", str(tmp_path / "state"))
    history_path = tmp_path / "state" / "history.jsonl"
    primary_model = "opencode/muse-spark-1.2-contributor-free"
    job = make_job(
        tmp_path,
        agent_kind="opencode",
        model=primary_model,
        fallback_model="openrouter/free",
    )
    config = RoutinesConfig(jobs=(job,))
    screen = (
        Path(__file__).parent
        / "fixtures"
        / "opencode2_screens"
        / "quota_shaped_settled_error.txt"
    ).read_text()
    client = SettledQuotaScreenClient(quota_model=primary_model, screen=screen)

    t0 = datetime.now(UTC).replace(microsecond=0)
    run_tick(config, history_path, client=client, now=t0)  # type: ignore[arg-type] # registers
    t1 = t0 + timedelta(minutes=1)
    outcome = run_tick(config, history_path, client=client, now=t1)  # type: ignore[arg-type]

    assert outcome.summaries == ("a: done",)
    assert outcome.any_job_failed is False

    records = read_job(history_path, job.name)
    run_records = [r for r in records if r.run_id is not None]
    # primary "running" + primary "failed" (quota_exhausted) + fallback "running" + fallback "done"
    assert [r.state for r in run_records] == ["running", "failed", "running", "done"]
    primary_run, primary_failed, fallback_running, fallback_done = run_records
    assert primary_failed.extra is not None
    assert primary_failed.extra["reason"] == "quota_exhausted"
    assert fallback_running.extra is not None
    assert fallback_running.extra["reason"] == "fallback_retry"
    assert fallback_running.extra["primary_run_id"] == primary_run.run_id
    assert fallback_done.run_id == fallback_running.run_id != primary_run.run_id


class BlockedQuotaScreenClient(FakeClient):
    """The real Zen 429 shape: herdr reports the primary model's run `blocked` (not idle)
    with Zen's quota screen on the visible screen and no report, while any other model (the
    fallback) succeeds normally. The blocked-settle scan is what must classify the primary as
    quota_exhausted so routine_flow retries it on the fallback model."""

    def __init__(self, *, quota_model: str, screen: str, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.quota_model = quota_model
        self.screen = screen

    def agent_prompt_wait(self, *, target, text, timeout_ms):
        self._maybe_raise("agent_prompt_wait")
        if self._last_model == self.quota_model:
            return "blocked"  # exhausted: no report, pane left for the blocked path
        Path(text.rsplit(maxsplit=1)[-1]).write_text("# ok\n")
        return self.settle_status

    def agent_read_visible(self, target, *, lines=200):
        if self._last_model == self.quota_model:
            return self.screen
        return ""


def test_fallback_model_retried_after_blocked_quota_screen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The one real Zen 429 on record was reported `blocked`, not idle: the blocked-settle
    scan records the primary as quota_exhausted and the same tick re-runs the job on
    fallback_model, instead of leaving it failed/blocked with no recovery."""
    monkeypatch.setenv("HERDR_PLUGIN_STATE_DIR", str(tmp_path / "state"))
    history_path = tmp_path / "state" / "history.jsonl"
    primary_model = "opencode/deepseek-v4.1-flash-free"
    job = make_job(
        tmp_path,
        agent_kind="opencode",
        model=primary_model,
        fallback_model="openrouter/free",
    )
    config = RoutinesConfig(jobs=(job,))
    screen = (
        Path(__file__).parent
        / "fixtures"
        / "opencode2_screens"
        / "quota_zen_free_limit_settled_error.txt"
    ).read_text()
    client = BlockedQuotaScreenClient(quota_model=primary_model, screen=screen)

    t0 = datetime.now(UTC).replace(microsecond=0)
    run_tick(config, history_path, client=client, now=t0)  # type: ignore[arg-type] # registers
    t1 = t0 + timedelta(minutes=1)
    outcome = run_tick(config, history_path, client=client, now=t1)  # type: ignore[arg-type]

    assert outcome.summaries == ("a: done",)
    assert outcome.any_job_failed is False

    records = read_job(history_path, job.name)
    run_records = [r for r in records if r.run_id is not None]
    # primary "running" + primary "failed" (quota_exhausted) + fallback "running" + fallback "done"
    assert [r.state for r in run_records] == ["running", "failed", "running", "done"]
    primary_run, primary_failed, fallback_running, fallback_done = run_records
    assert primary_failed.extra is not None
    assert primary_failed.extra["reason"] == "quota_exhausted"
    assert fallback_running.extra is not None
    assert fallback_running.extra["reason"] == "fallback_retry"
    assert fallback_running.extra["primary_run_id"] == primary_run.run_id
    assert fallback_done.run_id == fallback_running.run_id != primary_run.run_id


class NudgeWritesReportClient(FakeClient):
    """The job's own prompt settles idle/done without writing a report; the issue-032
    no_report nudge (the second agent_prompt_wait call) is what actually writes it. Verifies
    the nudge's `RunOutcome.nudged` flag reaches the terminal history record via
    `_outcome_extra`, not just the in-process RunOutcome."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._prompt_calls = 0
        self._report_path: Path | None = None

    def agent_prompt_wait(self, *, target, text, timeout_ms):
        self._maybe_raise("agent_prompt_wait")
        self._prompt_calls += 1
        if self._prompt_calls == 1:
            # The job's own prompt has $ROUTINE_REPORT already substituted to a real path
            # (see runner.execute_run); capture it, but don't write it yet. The nudge prompt
            # (the second call) references the same path in prose, not as its last token, so
            # it can't be re-derived from `text` the way the first call's can.
            self._report_path = Path(text.rsplit(maxsplit=1)[-1])
        elif self._prompt_calls >= 2 and self._report_path is not None:
            self._report_path.write_text("# ok\n")
        return self.settle_status


def test_history_records_a_nudged_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Acceptance (issue 032): when the one-shot no_report nudge is what produces the report,
    the run's terminal history record distinguishes it from a first-try success."""
    monkeypatch.setenv("HERDR_PLUGIN_STATE_DIR", str(tmp_path / "state"))
    history_path = tmp_path / "state" / "history.jsonl"
    job = make_job(tmp_path)
    config = RoutinesConfig(jobs=(job,))
    client = NudgeWritesReportClient(settle_status="idle")

    t0 = datetime.now(UTC).replace(microsecond=0)
    run_tick(config, history_path, client=client, now=t0)  # type: ignore[arg-type] # registers
    t1 = t0 + timedelta(minutes=1)
    outcome = run_tick(config, history_path, client=client, now=t1)  # type: ignore[arg-type]

    assert outcome.summaries == ("a: done",)
    records = read_job(history_path, job.name)
    done_record = next(r for r in records if r.state == "done")
    assert done_record.extra is not None
    assert done_record.extra["nudged"] is True


class ReapsStaleAgentClient(FakeClient):
    """First `agent start` fails `agent_name_taken` (a prior run left a blocked agent under
    the recurring name); `sticky_agent_pane` finds it, the runner force-closes it and the
    retry succeeds (issue 051)."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._starts = 0
        self.closed_panes: list[str] = []

    def agent_start(
        self, *, name, kind, pane_id, start_timeout_ms, model=None, session_id=None
    ):
        self._starts += 1
        if self._starts == 1:
            raise HerdrCliError(
                f"herdr server error running agent start {name}: name is already used",
                exit_code=1,
                error_body={"error": {"code": "agent_name_taken"}},
            )
        self._last_model = model

    def sticky_agent_pane(self, name):
        return ("w7:p9", "blocked")

    def pane_close(self, pane_id):
        self.closed_panes.append(pane_id)


def test_history_and_notification_surface_a_reaped_stale_agent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Acceptance (issue 051): a run that only started because the runner force-closed a
    prior run's parked blocked agent is not a silent success — the terminal history record
    carries `reaped_stale_agent` and the notification is a 'done' finding, not plain success."""
    monkeypatch.setenv("HERDR_PLUGIN_STATE_DIR", str(tmp_path / "state"))
    history_path = tmp_path / "state" / "history.jsonl"
    job = make_job(tmp_path)
    config = RoutinesConfig(jobs=(job,))
    client = ReapsStaleAgentClient(settle_status="idle")

    t0 = datetime.now(UTC).replace(microsecond=0)
    t1 = t0 + timedelta(minutes=1)
    run_tick(config, history_path, client=client, now=t0)  # type: ignore[arg-type] # registers
    outcome = run_tick(config, history_path, client=client, now=t1)  # type: ignore[arg-type]

    assert outcome.summaries == ("a: done",)
    assert client.closed_panes == ["w7:p9"]
    done_record = next(r for r in read_job(history_path, job.name) if r.state == "done")
    assert done_record.extra is not None
    assert done_record.extra["reaped_stale_agent"] is True
    title, body, _sound = client.notifications[-1]
    assert title == "herdr-routines: a done"
    assert body is not None and "issue 051" in body


def test_fallback_retry_uses_a_distinct_branch_in_worktree_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression (PR #65 review, confirmed by two independent reviewers): the fallback's
    run_id must not share the primary's timestamp suffix, or `build_branch_name` produces the
    identical branch name for both attempts. For `workspace: worktree` (the default, and what
    fitted-pr-review* uses), that collides with the primary's still-existing branch/worktree and
    `worktree_create` fails. `test_fallback_model_retried_once_after_quota_exhausted` alone
    can't catch this: `make_job` defaults to `workspace="root"`, which never calls
    `worktree_create` at all.

    `t0`/`t1` are pinned to a `:00`-second minute boundary deliberately, not just any timestamp:
    the production timer (`deploy/systemd/herdr-routines.timer`, `OnCalendar=*:0/5`) fires
    ticks right on `:00`, so `result.occurrence` (floored to the minute) and `now` (wall-clock)
    coincide almost every real run. An earlier version of this test used
    `datetime.now(UTC).replace(microsecond=0)`, which only exercised this collision when the
    real wall-clock second happened to be `:00` (~1/60 of runs) — a CI flake (see PR #72) that
    was actually this exact production bug caught by accident. Pinning to a boundary makes the
    regression deterministic instead of a lottery."""
    monkeypatch.setenv("HERDR_PLUGIN_STATE_DIR", str(tmp_path / "state"))
    history_path = tmp_path / "state" / "history.jsonl"
    job = make_job(
        tmp_path,
        workspace="worktree",
        agent_kind="opencode",
        model="opencode/muse-spark-1.2-contributor-free",
        fallback_model="openrouter/free",
    )
    config = RoutinesConfig(jobs=(job,))
    client = FakeClient(
        settle_status="idle",
        quota_exhausted_for_model="opencode/muse-spark-1.2-contributor-free",
    )

    t0 = datetime(2026, 1, 1, 0, 5, 0, tzinfo=UTC)
    run_tick(config, history_path, client=client, now=t0)  # type: ignore[arg-type] # registers
    t1 = t0 + timedelta(minutes=1)
    outcome = run_tick(config, history_path, client=client, now=t1)  # type: ignore[arg-type]

    assert outcome.summaries == ("a: done",)
    assert outcome.any_job_failed is False

    records = read_job(history_path, job.name)
    branches = {r.extra["branch"] for r in records if r.extra and r.extra.get("branch")}
    assert len(branches) == 2, (
        f"expected distinct primary/fallback branches, got {branches}"
    )


def test_no_fallback_retry_when_fallback_model_not_set(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without a configured fallback_model, quota_exhausted is terminal — no change from
    pre-fallback behavior."""
    monkeypatch.setenv("HERDR_PLUGIN_STATE_DIR", str(tmp_path / "state"))
    history_path = tmp_path / "state" / "history.jsonl"
    job = make_job(
        tmp_path,
        agent_kind="opencode",
        model="opencode/muse-spark-1.2-contributor-free",
    )
    config = RoutinesConfig(jobs=(job,))
    client = FakeClient(
        settle_status="idle",
        quota_exhausted_for_model="opencode/muse-spark-1.2-contributor-free",
    )

    t0 = datetime.now(UTC).replace(microsecond=0)
    run_tick(config, history_path, client=client, now=t0)  # type: ignore[arg-type] # registers
    t1 = t0 + timedelta(minutes=1)
    outcome = run_tick(config, history_path, client=client, now=t1)  # type: ignore[arg-type]

    assert outcome.summaries == ("a: failed (quota_exhausted)",)
    assert outcome.any_job_failed is True

    records = read_job(history_path, job.name)
    run_records = [r for r in records if r.run_id is not None]
    assert [r.state for r in run_records] == ["running", "failed"]


# -- issue 118: a routine's fallback shares the first agent's time limit ---------------


class LateWallClient(FakeClient):
    """Moves `clock` as a run would: each agent start takes a minute, the walled model works
    for `wall_after_s` before its quota wall, and the other one uses all the time it gets."""

    START_S = 60

    def __init__(self, clock: list[float], *, wall_after_s: int) -> None:
        super().__init__(quota_exhausted_for_model="vendor/first")
        self.clock = clock
        self.wall_after_s = wall_after_s
        self.models: list[str | None] = []
        self.fallback_timeouts_ms: list[int] = []
        self.on_fallback_end: Callable[[], None] = lambda: None

    def agent_start(self, *, model=None, **kwargs):
        super().agent_start(model=model, **kwargs)
        self.models.append(model)
        self.clock[0] += self.START_S

    def agent_prompt_wait_with_watchdog(self, **kwargs):
        if self._last_model == self.quota_exhausted_for_model:
            self.clock[0] += self.wall_after_s
        return super().agent_prompt_wait_with_watchdog(**kwargs)

    def agent_prompt_wait(self, *, target, text, timeout_ms):
        self.fallback_timeouts_ms.append(timeout_ms)
        self.clock[0] += timeout_ms / 1000
        self.on_fallback_end()
        return super().agent_prompt_wait(
            target=target, text=text, timeout_ms=timeout_ms
        )


class LateWallWorld:
    """A one-hour routine with a fallback, due at `now`, whose model hits its wall late."""

    def __init__(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        *,
        wall_after_s: int,
        **job_overrides: Any,
    ) -> None:
        monkeypatch.setenv("HERDR_PLUGIN_STATE_DIR", str(tmp_path / "state"))
        self.clock = [0.0]
        # The shared `time` module, so every reader of the monotonic clock follows it.
        monkeypatch.setattr(
            "herdr_routines.agent_run.time.monotonic", lambda: self.clock[0]
        )
        self.job = make_job(
            tmp_path,
            model="vendor/first",
            fallback_model="vendor/second",
            timeout_ms=3_600_000,
            start_timeout_ms=120_000,
            **job_overrides,
        )
        self.client = LateWallClient(self.clock, wall_after_s=wall_after_s)
        self.history_path = tmp_path / "state" / "history.jsonl"
        self.config = RoutinesConfig(jobs=(self.job,))
        registered = datetime.now(UTC).replace(microsecond=0)
        self.now = registered + timedelta(minutes=1)
        self._tick(registered)

    def _tick(self, now: datetime) -> None:
        run_tick(self.config, self.history_path, client=self.client, now=now)  # type: ignore[arg-type]

    def tick(self) -> list[HistoryRecord]:
        """Run the due occurrence and return its rows."""
        self._tick(self.now)
        return [
            r
            for r in read_job(self.history_path, self.job.name)
            if r.state != "registered"
        ]


def test_a_routines_fallback_gets_what_is_left_of_the_time_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = LateWallWorld(tmp_path, monkeypatch, wall_after_s=50 * 60)

    rows = world.tick()

    # An hour, less 50 minutes of work and the start of each agent.
    assert world.client.fallback_timeouts_ms == [480_000]
    assert world.clock[0] * 1000 <= tick_budget_ms(world.job)
    assert [r.state for r in rows] == ["running", "failed", "running", "done"]
    assert rows[0].run_id == rows[1].run_id != rows[2].run_id == rows[3].run_id


def test_status_says_running_until_a_late_fallback_ends(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    world = LateWallWorld(tmp_path, monkeypatch, wall_after_s=50 * 60)
    monkeypatch.setattr(cli, "_load_config_or_exit", lambda _args: world.config)

    class _Clock(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> datetime:  # type: ignore[override]
            return world.now + timedelta(seconds=world.clock[0])

    monkeypatch.setattr(cli, "datetime", _Clock)
    seen: list[str] = []

    def status() -> None:
        capsys.readouterr()
        assert cli.main(["status"]) == 0
        seen.append(capsys.readouterr().out.strip())

    world.client.on_fallback_end = status

    world.tick()

    assert [line.rsplit("; ", 1)[-1] for line in seen] == ["running"], seen


def test_a_wall_too_late_for_a_fallback_ends_the_run_and_says_why(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = LateWallWorld(
        tmp_path,
        monkeypatch,
        wall_after_s=56 * 60,
        retry_attempts=1,
        retry_on=("quota_exhausted",),
    )

    rows = world.tick()

    assert world.client.models == ["vendor/first"]
    assert [r.state for r in rows] == ["running", "failed", "scheduled"]
    failed, scheduled = (r.extra or {} for r in rows[1:])
    assert failed["reason"] == "quota_exhausted"
    assert failed["error"] == (
        "failure marker matched: 'Free usage exceeded'; "
        "fallback_model=vendor/second not started: 180s left of 3600s"
    )
    assert scheduled["retry_of"] == rows[0].run_id == rows[1].run_id
    assert len(world.client.notifications) == 1


def test_failure_flagged_when_a_due_job_actually_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression: this is the scenario verified 3x on the Pi — the herdr server dies mid-run,
    the job's own history record correctly says `failed`, but the tick's own exit code must
    also reflect it so systemd (and any monitoring watching unit state) can see the failure."""
    monkeypatch.setenv("HERDR_PLUGIN_STATE_DIR", str(tmp_path / "state"))
    history_path = tmp_path / "state" / "history.jsonl"
    job = make_job(tmp_path)
    config = RoutinesConfig(jobs=(job,))
    client = FakeClient(fail_at="agent_start")

    t0 = datetime.now(UTC).replace(microsecond=0)
    run_tick(config, history_path, client=client, now=t0)  # type: ignore[arg-type] # registers
    t1 = t0 + timedelta(minutes=1)
    outcome = run_tick(config, history_path, client=client, now=t1)  # type: ignore[arg-type]

    assert outcome.summaries == ("a: failed (agent_start_failed)",)
    assert outcome.any_job_failed is True


def test_failure_not_flagged_for_a_merely_missed_job(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A job outside its catch-up window is a scheduling outcome, not an operational failure —
    must not flip the tick's exit code. `late` in schedule.decide() is (now - latest
    occurrence), so a once-daily cron with `now` registered just before midnight and evaluated
    well after it is what actually exercises MISSED — a per-minute cron never does, since
    `now` is always within a minute of its own latest occurrence."""
    monkeypatch.setenv("HERDR_PLUGIN_STATE_DIR", str(tmp_path / "state"))
    history_path = tmp_path / "state" / "history.jsonl"
    job = make_job(tmp_path, cron="0 0 * * *", catch_up_minutes=1)
    config = RoutinesConfig(jobs=(job,))
    client = FakeClient()

    t0 = datetime(2026, 1, 1, 23, 0, 0, tzinfo=UTC)
    run_tick(config, history_path, client=client, now=t0)  # type: ignore[arg-type] # registers
    t1 = datetime(2026, 1, 2, 2, 0, 0, tzinfo=UTC)  # 2h past the 00:00 occurrence
    outcome = run_tick(config, history_path, client=client, now=t1)  # type: ignore[arg-type]

    assert outcome.summaries == ("a: missed",)
    assert outcome.any_job_failed is False


def test_failure_not_flagged_for_a_skipped_job(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A job skipped because it's already running/live is not this tick's own failure."""
    monkeypatch.setenv("HERDR_PLUGIN_STATE_DIR", str(tmp_path / "state"))
    history_path = tmp_path / "state" / "history.jsonl"
    job = make_job(tmp_path)
    config = RoutinesConfig(jobs=(job,))

    class LiveAgentClient(FakeClient):
        def agent_statuses(self) -> dict[str, str]:
            return {job.agent_name: "working"}

    client = LiveAgentClient()
    now = datetime.now(UTC)
    run_tick(config, history_path, client=client, now=now)  # type: ignore[arg-type] # registers
    outcome = run_tick(config, history_path, client=client, now=now)  # type: ignore[arg-type]

    assert outcome.summaries == ("a: skipped (agent already live)",)
    assert outcome.any_job_failed is False


def test_failure_not_flagged_for_the_stale_running_recovery_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stale `running` record (a previous tick crashed mid-run, this tick recovers by
    writing `interrupted_unknown` for it) is about a *past* tick's execution, not this one's —
    per TickOutcome's docstring, only a job this tick itself executes and settles on a
    non-"done" state should flip any_job_failed. This tick then goes on to evaluate (and here,
    run) the job fresh, which is the whole point of "fall through" in _process_job."""
    monkeypatch.setenv("HERDR_PLUGIN_STATE_DIR", str(tmp_path / "state"))
    history_path = tmp_path / "state" / "history.jsonl"
    job = make_job(tmp_path)
    config = RoutinesConfig(jobs=(job,))
    client = FakeClient(settle_status="idle")

    t0 = datetime.now(UTC).replace(microsecond=0)
    run_tick(config, history_path, client=client, now=t0)  # type: ignore[arg-type] # registers

    # Simulate a crashed prior tick: a "running" record with no terminal record for its run_id,
    # old enough (past timeout_ms + STALE_MARGIN) that the tick finds it stale.
    stale_ts = t0 + timedelta(seconds=1)
    append(
        history_path,
        HistoryRecord(
            ts=stale_ts,
            job=job.name,
            state="running",
            run_id="a-stale-run",
            extra={"scheduled_for": stale_ts.isoformat(), "late_seconds": 0},
        ),
    )
    t1 = stale_ts + timedelta(milliseconds=job.timeout_ms) + timedelta(minutes=10)

    # This tick detects the staleness, records `interrupted_unknown`, and (per the "fall
    # through" comment in _process_job) does not treat that as a block — but since the record
    # it just wrote for `since` in schedule.decide() carries this same tick's own `now`, the
    # (since, now] window is necessarily empty, so this tick itself always evaluates NOT_DUE.
    # The point of falling through is that the *next* tick, once a real cron occurrence has
    # passed, can run the job — not that this same tick immediately does.
    outcome1 = run_tick(config, history_path, client=client, now=t1)  # type: ignore[arg-type]
    assert outcome1.summaries == ("a: not due",)
    assert outcome1.any_job_failed is False

    t2 = t1 + timedelta(minutes=1)
    outcome2 = run_tick(config, history_path, client=client, now=t2)  # type: ignore[arg-type]
    assert outcome2.summaries == ("a: done",)
    assert outcome2.any_job_failed is False

    states = [r.state for r in read_job(history_path, job.name)]
    assert "interrupted_unknown" in states  # the stale record was written as expected
    assert states[-1] == "done"  # and the job was not blocked from ever running again


# ---------------------------------------------------------------------------
# Auto-fix tick integration tests
# ---------------------------------------------------------------------------


def make_auto_fix_job(tmp_path: Path, **overrides: Any) -> Job:
    from herdr_routines.config import GateCheck

    job = Job(
        name="auto-fix-prs",
        enabled=True,
        cron="* * * * *",
        repo=tmp_path,
        workspace="worktree",
        base="main",
        agent_kind="claude",
        model=None,
        prompt="",
        timeout_ms=5_000,
        start_timeout_ms=30_000,
        catch_up_minutes=120,
        timezone="UTC",
        on_missed="log",
        checks=(GateCheck(kind="pr_health"),),
        target="pr",
        max_workers_per_tick=3,
        max_attempts_per_target=3,
        kind="gated",
    )
    return replace(job, **overrides)


def MockGhClient() -> FakeGitHub:
    """GitHub with no open PR. A test that supplies its own PR reads it as one with no
    check and no review thread."""

    def pull_request(*, number: int) -> PullRequestDetail:
        return pr(number)

    return FakeGitHub(prs=[], threads=feedback(), on={"pull_request": pull_request})


class MockSubprocess:
    """Mocks subprocess.run for git remote detection."""

    class Result:
        returncode = 0
        stdout = "git@github.com:test/repo.git"
        stderr = ""

    @staticmethod
    def run(*args, **kwargs):
        return MockSubprocess.Result()


def test_auto_fix_tick_registers_and_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Auto-fix job registers on first tick, runs enumeration on second."""
    monkeypatch.setenv("HERDR_PLUGIN_STATE_DIR", str(tmp_path / "state"))
    history_path = tmp_path / "state" / "history.jsonl"

    job = make_auto_fix_job(tmp_path)
    config = RoutinesConfig(jobs=(job,))
    client = FakeFullClient()

    patch_dispatch(monkeypatch, "RealGhClient", MockGhClient)
    patch_dispatch(monkeypatch, "subprocess", MockSubprocess())

    t0 = datetime.now(UTC).replace(microsecond=0)
    outcome1 = run_tick(config, history_path, client=client, now=t0)  # type: ignore[arg-type]
    assert "registered" in outcome1.summaries[0]

    t1 = t0 + timedelta(minutes=1)
    outcome2 = run_tick(config, history_path, client=client, now=t1)  # type: ignore[arg-type]
    # Empty PR list: enumerated=0, eligible=0, dispatched=0, skipped=0
    assert "enumerated=0" in outcome2.summaries[0]
    assert outcome2.any_job_failed is False


def test_auto_fix_tick_skips_when_already_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Auto-fix job is skipped when already running."""
    monkeypatch.setenv("HERDR_PLUGIN_STATE_DIR", str(tmp_path / "state"))
    history_path = tmp_path / "state" / "history.jsonl"

    job = make_auto_fix_job(tmp_path)
    config = RoutinesConfig(jobs=(job,))

    class LiveAgentClient(FakeFullClient):
        def agent_statuses(self) -> dict[str, str]:
            return {job.agent_name: "working"}

    client = LiveAgentClient()
    now = datetime.now(UTC)
    run_tick(config, history_path, client=client, now=now)  # type: ignore[arg-type]
    outcome = run_tick(config, history_path, client=client, now=now)  # type: ignore[arg-type]

    assert "skipped (agent already live)" in outcome.summaries[0]
    assert outcome.any_job_failed is False


def test_auto_fix_tick_max_attempts_skip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When max_attempts_per_pr is exceeded, the PR is skipped with
    max_attempts_exceeded reason."""
    monkeypatch.setenv("HERDR_PLUGIN_STATE_DIR", str(tmp_path / "state"))
    history_path = tmp_path / "state" / "history.jsonl"

    from herdr_routines.config import GateCheck

    job = make_auto_fix_job(
        tmp_path,
        checks=(GateCheck(kind="pr_health"),),
        target="pr",
        max_workers_per_tick=3,
        max_attempts_per_target=2,
    )

    # Pre-populate history with 2 terminal records for PR 10
    t0 = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
    for i in range(2):
        append(
            history_path,
            HistoryRecord(
                ts=t0 + timedelta(minutes=i),
                job="auto-fix-prs",
                state="done",
                run_id=f"run-{i}",
                extra={"pr_number": 10, "attempt": i},
            ),
        )

    count = attempt_count_for_pr(history_path, "auto-fix-prs", 10)
    assert count == 2

    # Verify the attempt count logic works
    assert count >= job.max_attempts_per_target


# -- notify_policy (issue 009) --------------------------------------------------------
#
# Assert against notifications a fake client actually recorded across a realistic tick,
# not against the gating predicate in isolation (`_notify_gate` is exercised only as a
# byproduct here) — the risk this guards against is a call site nobody remembered to gate,
# which a unit test of the predicate alone would never catch.


# Real `gh pr view --json statusCheckRollup` entries, trimmed: an Actions check has a
# `status` and a `conclusion` and no `state`; a commit status has only a `state`.
_ACTIONS_CHECK_FAILED: dict[str, object] = {
    "__typename": "CheckRun",
    "name": "Tests (Python)",
    "workflowName": "CI",
    "status": "COMPLETED",
    "conclusion": "FAILURE",
    "startedAt": "2026-11-30T05:13:43Z",
    "completedAt": "2026-11-30T05:15:11Z",
    "detailsUrl": "https://github.com/guidodinello/herdr-routines/actions/runs/46358153629/job/141646984550",
}
_ACTIONS_CHECK_RUNNING: dict[str, object] = _ACTIONS_CHECK_FAILED | {
    "name": "Lint Python",
    "status": "IN_PROGRESS",
    "conclusion": "",
    "completedAt": "0001-01-01T00:00:00Z",
}
_COMMIT_STATUS_FAILED: dict[str, object] = {
    "__typename": "StatusContext",
    "context": "CLA Signing",
    "state": "FAILURE",
    "startedAt": "2026-12-24T17:00:42Z",
    "targetUrl": "",
}


def _eligible_pr(number: int, head_sha: str | None) -> PullRequestDetail:
    """An open PR with a failed check and no review thread."""
    return pr(
        number,
        head_ref=f"auto/fix-{number}",
        head_sha=head_sha,
        checks=(check("Tests (Python)"),),
    )


def EligiblePrGhClient() -> FakeGitHub:
    """One PR (#42) eligible via a failing CI check, so the pr-target dispatch loop
    actually reaches `_dispatch_fix_worker` instead of stopping at an empty enumeration
    (see MockGhClient above, which returns none)."""
    return FakeGitHub(prs=[_eligible_pr(42, "sha-before")], threads=feedback())


class FakePrDispatchClient:
    """Enough of HerdrClient to let `_dispatch_fix_worker` settle a fix worker to
    "idle" without FakeFullClient's report-write trick, which assumes the prompt's last
    whitespace token is the report path — true for a plain routine's default prompt, not
    for `auto_fix.build_fix_prompt`'s multi-paragraph text."""

    def __init__(self) -> None:
        self._registered: dict[str, str] = {}
        self.notifications: list[tuple[str, str | None, str]] = []

    def tab_create(self, *, cwd, label=None):
        return "w1:p1"

    def agent_start(
        self, *, name, kind, pane_id, start_timeout_ms, model=None, session_id=None
    ):
        self._registered[name] = "working"

    def agent_interactive_ready(self, target):
        return True

    def agent_prompt_wait_with_watchdog(
        self, *, target, text, timeout_ms, poll_interval_s=30.0, on_poll=None
    ):
        self._registered[target] = "idle"
        return "idle"

    def agent_read_visible(self, target, *, lines=200):
        return ""

    def pane_close(self, pane_id):
        pass

    def agent_statuses(self) -> dict[str, str]:
        return dict(self._registered)

    def notification_show(self, title, *, body=None, sound="none"):
        self.notifications.append((title, body, sound))


def _register_and_run_auto_fix_job(
    job: Job,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    gh_client: object,
    client: object,
) -> tuple[Path, Any]:
    """Register on tick 1, dispatch on tick 2 — the shared shape every auto-fix tick
    test in this section needs."""
    monkeypatch.setenv("HERDR_PLUGIN_STATE_DIR", str(tmp_path / "state"))
    history_path = tmp_path / "state" / "history.jsonl"
    config = RoutinesConfig(jobs=(job,))
    patch_dispatch(monkeypatch, "RealGhClient", lambda: gh_client)
    patch_dispatch(monkeypatch, "subprocess", MockSubprocess())
    # These tests pin notification policy, not the post-settle gates (issue 070), and the
    # mocked subprocess has no real worktree for them to read.
    patch_dispatch(monkeypatch, "_verify_fix_worker", lambda *args, **kwargs: ())

    t0 = datetime.now(UTC).replace(microsecond=0)
    run_tick(config, history_path, client=client, now=t0)  # type: ignore[arg-type]
    t1 = t0 + timedelta(minutes=1)
    outcome = run_tick(config, history_path, client=client, now=t1)  # type: ignore[arg-type]
    return history_path, outcome


def _register_then_populate_over_cap_pr(
    job: Job, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Path:
    """Register the job on its own (gh-free) tick, then append 3 terminal attempt
    records for PR 42 (>= max_attempts_per_target=3) directly to history — so the
    *next* tick's dispatch loop hits the max_attempts_exceeded skip branch on its first
    and only pass, rather than a second registration-era tick also reaching (and
    double-counting notifications from) the dispatch loop."""
    monkeypatch.setenv("HERDR_PLUGIN_STATE_DIR", str(tmp_path / "state"))
    history_path = tmp_path / "state" / "history.jsonl"
    config = RoutinesConfig(jobs=(job,))
    t_register = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
    run_tick(config, history_path, client=FakeFullClient(), now=t_register)  # type: ignore[arg-type]
    for i in range(3):
        append(
            history_path,
            HistoryRecord(
                ts=t_register + timedelta(minutes=i + 1),
                job=job.name,
                state="done",
                run_id=f"run-{i}",
                extra={"pr_number": 42, "attempt": i},
            ),
        )
    return history_path


def test_notify_policy_default_notifies_clean_gate_done(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pr-target gate job that finds nothing eligible is a clean terminal "success" —
    the default "terminal" policy still notifies once per run (issue 009's acceptance
    criteria: "the final report ... or a failure", not silence on success); only
    mid-run progress pings are new-to-suppress."""
    job = make_auto_fix_job(tmp_path)
    assert job.notify_policy == "terminal"
    client = FakeFullClient()
    _history_path, outcome = _register_and_run_auto_fix_job(
        job, tmp_path, monkeypatch, gh_client=MockGhClient(), client=client
    )
    assert "enumerated=0" in outcome.summaries[0]
    assert len(client.notifications) == 1
    assert client.notifications[0][0] == "herdr-routines: auto-fix-prs done"


def test_notify_policy_on_failure_suppresses_clean_gate_done(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Same clean run, but the explicit on-failure policy — the strictest tier — stays
    silent since nothing failed."""
    job = make_auto_fix_job(tmp_path, notify_policy="on-failure")
    client = FakeFullClient()
    _history_path, outcome = _register_and_run_auto_fix_job(
        job, tmp_path, monkeypatch, gh_client=MockGhClient(), client=client
    )
    assert "enumerated=0" in outcome.summaries[0]
    assert client.notifications == []


def test_notify_policy_default_notifies_spent_pr_and_aggregate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A PR out of attempts needs a human, so it notifies as a failure the first time
    (issue 105); the job's own aggregate (a clean "success" here, since nothing was
    dispatched) follows under the default "terminal" policy."""
    job = make_auto_fix_job(tmp_path)
    history_path_dest = _register_then_populate_over_cap_pr(job, tmp_path, monkeypatch)
    config = RoutinesConfig(jobs=(job,))
    client = FakeFullClient()
    patch_dispatch(monkeypatch, "RealGhClient", EligiblePrGhClient)
    patch_dispatch(monkeypatch, "subprocess", MockSubprocess())

    t2 = datetime(2026, 1, 1, 1, 0, 0, tzinfo=UTC)
    outcome = run_tick(config, history_path_dest, client=client, now=t2)  # type: ignore[arg-type]

    assert "eligible=1" in outcome.summaries[0]
    assert "skipped=1" in outcome.summaries[0]
    assert [title for title, *_ in client.notifications] == [
        "herdr-routines: auto-fix-prs PR #42 skipped",
        "herdr-routines: auto-fix-prs done",
    ]


def test_notify_policy_on_failure_notifies_spent_pr_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Same spent PR as above under on-failure: its one-time report is delivered, the
    clean aggregate is not."""
    job = make_auto_fix_job(tmp_path, notify_policy="on-failure")
    history_path_dest = _register_then_populate_over_cap_pr(job, tmp_path, monkeypatch)
    config = RoutinesConfig(jobs=(job,))
    client = FakeFullClient()
    patch_dispatch(monkeypatch, "RealGhClient", EligiblePrGhClient)
    patch_dispatch(monkeypatch, "subprocess", MockSubprocess())

    t2 = datetime(2026, 1, 1, 1, 0, 0, tzinfo=UTC)
    outcome = run_tick(config, history_path_dest, client=client, now=t2)  # type: ignore[arg-type]

    assert "eligible=1" in outcome.summaries[0]
    assert "skipped=1" in outcome.summaries[0]
    assert [title for title, *_ in client.notifications] == [
        "herdr-routines: auto-fix-prs PR #42 skipped"
    ]


def test_notify_policy_always_shows_per_pr_skip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Same over-cap PR again, but notify_policy: always must surface both the
    per-PR skip and the job's own aggregate done notification — the one policy value
    that restores full pre-issue-009 per-tick pinging."""
    job = make_auto_fix_job(tmp_path, notify_policy="always")
    history_path_dest = _register_then_populate_over_cap_pr(job, tmp_path, monkeypatch)
    config = RoutinesConfig(jobs=(job,))
    client = FakeFullClient()
    patch_dispatch(monkeypatch, "RealGhClient", EligiblePrGhClient)
    patch_dispatch(monkeypatch, "subprocess", MockSubprocess())

    t2 = datetime(2026, 1, 1, 1, 0, 0, tzinfo=UTC)
    run_tick(config, history_path_dest, client=client, now=t2)  # type: ignore[arg-type]

    titles = [n[0] for n in client.notifications]
    assert "herdr-routines: auto-fix-prs PR #42 skipped" in titles
    assert "herdr-routines: auto-fix-prs done" in titles


def test_notify_policy_on_finding_surfaces_dispatched_fix_but_on_failure_does_not(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A gate that actually finds and dispatches a fix for an eligible PR is a
    "finding", not a plain "success" — on-finding surfaces this even though the job
    itself didn't fail, while the stricter on-failure policy stays silent since nothing
    failed. (The default "terminal" policy would also notify here, same as "on-finding"
    — this test isolates the on-failure/on-finding boundary specifically.)"""
    job_on_failure = make_auto_fix_job(
        tmp_path, name="auto-fix-prs", notify_policy="on-failure"
    )
    client_on_failure = FakePrDispatchClient()
    _hp, outcome_on_failure = _register_and_run_auto_fix_job(
        job_on_failure,
        tmp_path,
        monkeypatch,
        gh_client=EligiblePrGhClient(),
        client=client_on_failure,
    )
    assert "dispatched=1" in outcome_on_failure.summaries[0]
    assert client_on_failure.notifications == []

    # Fresh tmp_path/history for the on-finding run so the two don't share state.
    tmp_path2 = tmp_path / "on-finding"
    tmp_path2.mkdir()
    job_on_finding = make_auto_fix_job(
        tmp_path2, name="auto-fix-prs", notify_policy="on-finding"
    )
    client_on_finding = FakePrDispatchClient()
    _hp2, outcome_on_finding = _register_and_run_auto_fix_job(
        job_on_finding,
        tmp_path2,
        monkeypatch,
        gh_client=EligiblePrGhClient(),
        client=client_on_finding,
    )
    assert "dispatched=1" in outcome_on_finding.summaries[0]
    assert len(client_on_finding.notifications) == 1
    assert client_on_finding.notifications[0][0] == "herdr-routines: auto-fix-prs done"


def test_notify_policy_default_notifies_plain_routine_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A plain routine job's clean "done" is exactly the one-notification-per-run
    behavior issue 009's default must preserve — an unattended overnight run still gets
    its final "done" ping, just no mid-run noise (there is none for a plain routine)."""
    monkeypatch.setenv("HERDR_PLUGIN_STATE_DIR", str(tmp_path / "state"))
    history_path = tmp_path / "state" / "history.jsonl"
    job = make_job(tmp_path)
    assert job.notify_policy == "terminal"
    config = RoutinesConfig(jobs=(job,))
    client = FakeClient(settle_status="idle")

    t0 = datetime.now(UTC).replace(microsecond=0)
    run_tick(config, history_path, client=client, now=t0)  # type: ignore[arg-type] # registers
    t1 = t0 + timedelta(minutes=1)
    outcome = run_tick(config, history_path, client=client, now=t1)  # type: ignore[arg-type]

    assert outcome.summaries == ("a: done",)
    assert len(client.notifications) == 1
    assert client.notifications[0] == ("herdr-routines: a done", None, "done")


def test_notify_policy_on_failure_suppresses_plain_routine_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The explicit on-failure policy is the one that goes further than the default and
    stays silent on a clean success — useful for a frequently-run job (e.g.
    babysit-prs's `*/10` cron) where even one ping per clean run is too much."""
    monkeypatch.setenv("HERDR_PLUGIN_STATE_DIR", str(tmp_path / "state"))
    history_path = tmp_path / "state" / "history.jsonl"
    job = make_job(tmp_path, notify_policy="on-failure")
    config = RoutinesConfig(jobs=(job,))
    client = FakeClient(settle_status="idle")

    t0 = datetime.now(UTC).replace(microsecond=0)
    run_tick(config, history_path, client=client, now=t0)  # type: ignore[arg-type]
    t1 = t0 + timedelta(minutes=1)
    run_tick(config, history_path, client=client, now=t1)  # type: ignore[arg-type]

    assert client.notifications == []


def test_notify_policy_always_notifies_plain_routine_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HERDR_PLUGIN_STATE_DIR", str(tmp_path / "state"))
    history_path = tmp_path / "state" / "history.jsonl"
    job = make_job(tmp_path, notify_policy="always")
    config = RoutinesConfig(jobs=(job,))
    client = FakeClient(settle_status="idle")

    t0 = datetime.now(UTC).replace(microsecond=0)
    run_tick(config, history_path, client=client, now=t0)  # type: ignore[arg-type]
    t1 = t0 + timedelta(minutes=1)
    run_tick(config, history_path, client=client, now=t1)  # type: ignore[arg-type]

    assert len(client.notifications) == 1
    assert client.notifications[0] == ("herdr-routines: a done", None, "done")


def test_notify_policy_on_failure_still_notifies_a_real_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The strictest policy's whole point is "still notify on failure" — only clean
    successes are suppressed."""
    monkeypatch.setenv("HERDR_PLUGIN_STATE_DIR", str(tmp_path / "state"))
    history_path = tmp_path / "state" / "history.jsonl"
    job = make_job(tmp_path, notify_policy="on-failure")
    config = RoutinesConfig(jobs=(job,))
    client = FakeClient(fail_at="agent_prompt_wait")

    t0 = datetime.now(UTC).replace(microsecond=0)
    run_tick(config, history_path, client=client, now=t0)  # type: ignore[arg-type]
    t1 = t0 + timedelta(minutes=1)
    outcome = run_tick(config, history_path, client=client, now=t1)  # type: ignore[arg-type]

    assert outcome.any_job_failed is True
    assert len(client.notifications) == 1
    assert client.notifications[0][0] == "herdr-routines: a failed"


def test_notify_policy_default_still_notifies_a_real_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Same as above, under the actual default ("terminal") — a real failure notifies
    regardless of policy tier."""
    monkeypatch.setenv("HERDR_PLUGIN_STATE_DIR", str(tmp_path / "state"))
    history_path = tmp_path / "state" / "history.jsonl"
    job = make_job(tmp_path)
    config = RoutinesConfig(jobs=(job,))
    client = FakeClient(fail_at="agent_prompt_wait")

    t0 = datetime.now(UTC).replace(microsecond=0)
    run_tick(config, history_path, client=client, now=t0)  # type: ignore[arg-type]
    t1 = t0 + timedelta(minutes=1)
    outcome = run_tick(config, history_path, client=client, now=t1)  # type: ignore[arg-type]

    assert outcome.any_job_failed is True
    assert len(client.notifications) == 1
    assert client.notifications[0][0] == "herdr-routines: a failed"


def test_notify_policy_on_finding_surfaces_fallback_retry_but_on_failure_does_not(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A fallback_model retry (issue 022) means the primary model hit
    quota_exhausted — notable even though the job ultimately finished "done". on-finding
    surfaces it; the stricter on-failure policy stays silent since the job didn't fail.
    (The default "terminal" policy would also notify here, same as "on-finding" — this
    test isolates the on-failure/on-finding boundary specifically.)"""
    monkeypatch.setenv("HERDR_PLUGIN_STATE_DIR", str(tmp_path / "state"))
    history_path = tmp_path / "state" / "history.jsonl"
    job = make_job(
        tmp_path,
        model="primary-model",
        agent_kind="claude",
        fallback_model="fallback-model",
        notify_policy="on-failure",
    )
    config = RoutinesConfig(jobs=(job,))
    client = FakeClient(settle_status="idle", quota_exhausted_for_model="primary-model")

    t0 = datetime.now(UTC).replace(microsecond=0)
    run_tick(config, history_path, client=client, now=t0)  # type: ignore[arg-type]
    t1 = t0 + timedelta(minutes=1)
    outcome = run_tick(config, history_path, client=client, now=t1)  # type: ignore[arg-type]

    assert outcome.summaries == ("a: done",)
    assert client.notifications == []  # on-failure stays silent

    # Same scenario again under on-finding, fresh history — the fallback retry should
    # now surface as a "done" notification with the fallback_model noted in its body.
    history_path2 = tmp_path / "state" / "history2.jsonl"
    job_on_finding = replace(job, notify_policy="on-finding")
    config2 = RoutinesConfig(jobs=(job_on_finding,))
    client2 = FakeClient(
        settle_status="idle", quota_exhausted_for_model="primary-model"
    )
    run_tick(config2, history_path2, client=client2, now=t0)  # type: ignore[arg-type]
    outcome2 = run_tick(config2, history_path2, client=client2, now=t1)  # type: ignore[arg-type]

    assert outcome2.summaries == ("a: done",)
    assert len(client2.notifications) == 1
    title, body, _sound = client2.notifications[0]
    assert title == "herdr-routines: a done"
    assert body == "via fallback_model=fallback-model"


# -- failed checks in both rollup shapes (issue 106) -----------------------------------


class PromptRecordingClient(FakePrDispatchClient):
    def __init__(self) -> None:
        super().__init__()
        self.prompts: list[str] = []

    def agent_prompt_wait_with_watchdog(self, *, target, text, **kwargs: Any):
        self.prompts.append(text)
        return super().agent_prompt_wait_with_watchdog(
            target=target, text=text, **kwargs
        )


def _auto_fix_tick_over_checks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *checks: dict[str, object]
) -> tuple[list[str], list[Any], str]:
    """One `babysit-prs` tick over PR #42: the prompts sent, the PR's history rows and
    the job summary."""
    client = PromptRecordingClient()
    job = make_auto_fix_job(tmp_path)
    listed = wire_pr(
        42,
        headRefName="auto/fix-42",
        headRefOid="sha-before",
        statusCheckRollup=list(checks),
    )
    GhWire(prs=[listed]).install(monkeypatch)
    history_path, outcome = _register_and_run_auto_fix_job(
        job, tmp_path, monkeypatch, gh_client=RealGhClient(), client=client
    )
    rows = [
        r
        for r in read_job(history_path, job.name)
        if r.extra and r.extra.get("pr_number") == 42
    ]
    return client.prompts, rows, outcome.summaries[0]


def test_auto_fix_tick_dispatches_for_a_failed_actions_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prompts, rows, _summary = _auto_fix_tick_over_checks(
        tmp_path, monkeypatch, _ACTIONS_CHECK_FAILED
    )

    assert rows[-1].extra["eligible_reason"] == "ci_failure"
    assert "Tests (Python): FAILURE" in prompts[0]


def test_auto_fix_tick_does_not_wait_for_the_other_checks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed check is final, so one that is still running does not delay the fix, and
    is not itself reported as a failure."""
    prompts, _rows, _summary = _auto_fix_tick_over_checks(
        tmp_path, monkeypatch, _ACTIONS_CHECK_RUNNING, _ACTIONS_CHECK_FAILED
    )

    assert "Tests (Python): FAILURE" in prompts[0]
    assert "Lint Python" not in prompts[0]


def test_auto_fix_tick_leaves_a_pr_with_only_a_running_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prompts, rows, summary = _auto_fix_tick_over_checks(
        tmp_path, monkeypatch, _ACTIONS_CHECK_RUNNING
    )

    assert "eligible=0" in summary
    assert prompts == []
    assert rows == []


def test_auto_fix_tick_dispatches_for_a_failed_commit_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prompts, _rows, _summary = _auto_fix_tick_over_checks(
        tmp_path, monkeypatch, _COMMIT_STATUS_FAILED
    )

    assert "CLA Signing: FAILURE" in prompts[0]


_PIPELINE_RUN_ID = "20261224T000000Z"


def PipelinePrGhClient(pipeline_head: str | None = "sha-pipeline") -> FakeGitHub:
    """Red PR #41, on a pipeline run's branch, ahead of the red PR #42."""
    pipeline = replace(
        _eligible_pr(41, pipeline_head),
        head_ref=f"auto/pipeline-{_PIPELINE_RUN_ID}",
    )
    return FakeGitHub(
        prs=[pipeline, _eligible_pr(42, "sha-before")], threads=feedback()
    )


def _start_pipeline_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The `state.json` of a pipeline run that has written no terminal report yet."""
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    worktree = (
        home / ".herdr/worktrees/herdr-routines" / f"auto-pipeline-{_PIPELINE_RUN_ID}"
    )
    worktree.mkdir(parents=True)
    (worktree / "state.json").write_text(json.dumps({"run_id": _PIPELINE_RUN_ID}))


def _rows_of_pr(history_path: Path, job: Job, number: int) -> list[HistoryRecord]:
    return [
        r
        for r in read_job(history_path, job.name)
        if r.extra and r.extra.get("pr_number") == number
    ]


def test_auto_fix_tick_leaves_the_pr_of_a_running_pipeline_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _start_pipeline_run(tmp_path, monkeypatch)
    client = PromptRecordingClient()
    job = make_auto_fix_job(tmp_path, max_workers_per_tick=1)

    history_path, outcome = _register_and_run_auto_fix_job(
        job, tmp_path, monkeypatch, gh_client=PipelinePrGhClient(), client=client
    )

    assert "enumerated=2, eligible=1, dispatched=1, skipped=0" in outcome.summaries[0]
    assert _rows_of_pr(history_path, job, 41) == []
    assert _rows_of_pr(history_path, job, 42) != []
    assert [title for title, _, _ in client.notifications if "#41" in title] == []

    report = tmp_path / "state" / "reports" / f"pipeline-{_PIPELINE_RUN_ID}.md"
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text("## Outcome: failed\n")
    later = datetime.now(UTC).replace(microsecond=0) + timedelta(minutes=2)
    run_tick(
        RoutinesConfig(jobs=(job,)),
        history_path,
        client=client,  # type: ignore[arg-type]
        now=later,
    )

    assert _rows_of_pr(history_path, job, 41) != []


@pytest.mark.parametrize(
    ("attempts_spent", "pipeline_head"),
    [(3, "sha-pipeline"), (0, None)],
    ids=["out-of-attempts", "head-unknown"],
)
def test_auto_fix_tick_writes_no_skip_for_the_pr_of_a_running_pipeline(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    attempts_spent: int,
    pipeline_head: str | None,
) -> None:
    _start_pipeline_run(tmp_path, monkeypatch)
    client = PromptRecordingClient()
    job = make_auto_fix_job(tmp_path)
    history_path = tmp_path / "state" / "history.jsonl"
    before = datetime.now(UTC).replace(microsecond=0) - timedelta(days=1)
    for i in range(attempts_spent):
        append(
            history_path,
            HistoryRecord(
                ts=before + timedelta(minutes=i),
                job=job.name,
                state="done",
                extra={"pr_number": 41, "target": "pr"},
            ),
        )

    _history, outcome = _register_and_run_auto_fix_job(
        job,
        tmp_path,
        monkeypatch,
        gh_client=PipelinePrGhClient(pipeline_head),
        client=client,
    )

    assert "eligible=1, dispatched=1, skipped=0" in outcome.summaries[0]
    assert len(_rows_of_pr(history_path, job, 41)) == attempts_spent
    assert [title for title, _, _ in client.notifications if "#41" in title] == []


# -- repository: <url> ensure_repo gate (issue 016) ------------------------------------


def test_repo_url_tick_runner_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """runner.execute_run calls ensure_repo before any worktree/tab creation for repository jobs."""

    calls: list[str] = []

    def fake_ensure_repo(job):
        calls.append("ensure_repo")
        return job.repo

    monkeypatch.setattr("herdr_routines.runner.ensure_repo", fake_ensure_repo)

    job = make_job(tmp_path, repository="https://example.com/repo.git")
    client = FakeClient(settle_status="idle")
    monkeypatch.setenv("HERDR_PLUGIN_STATE_DIR", str(tmp_path / "state"))

    # execute_run should call ensure_repo before pane creation
    history_path = tmp_path / "state" / "history.jsonl"
    t0 = datetime.now(UTC).replace(microsecond=0)

    config = RoutinesConfig(jobs=(job,))
    run_tick(config, history_path, client=client, now=t0)  # type: ignore[arg-type]
    # After registration, run the job
    t1 = t0 + timedelta(minutes=1)
    run_tick(config, history_path, client=client, now=t1)  # type: ignore[arg-type]
    assert "ensure_repo" in calls


def test_plain_repo_job_is_synced_in_dispatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Issue 030 AC1: a plain `repo:` job (no `repository:` field) must still reach
    ensure_repo on the dispatch path — the call sites must not gate on
    `job.repository is not None` (regression: they did, until this fix)."""
    calls: list[str] = []

    def recording_ensure_repo(job):
        calls.append(job.name)
        return job.repo

    monkeypatch.setattr("herdr_routines.runner.ensure_repo", recording_ensure_repo)

    job = make_job(tmp_path)  # repository defaults to None: plain repo: job
    assert job.repository is None
    client = FakeClient(settle_status="idle")
    monkeypatch.setenv("HERDR_PLUGIN_STATE_DIR", str(tmp_path / "state"))

    history_path = tmp_path / "state" / "history.jsonl"
    t0 = datetime.now(UTC).replace(microsecond=0)

    config = RoutinesConfig(jobs=(job,))
    run_tick(config, history_path, client=client, now=t0)  # type: ignore[arg-type]
    t1 = t0 + timedelta(minutes=1)
    run_tick(config, history_path, client=client, now=t1)  # type: ignore[arg-type]

    assert calls == [job.name]


def test_plain_repo_job_sync_failure_is_mapped_to_failed_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Issue 030 AC2: ensure_repo raising for a plain repo: job (e.g. a diverged local
    checkout) must fail the run loudly, not be silently skipped because the dispatch
    site never called ensure_repo for a non-`repository:` job."""

    def failing_ensure_repo(job):
        raise RuntimeError("non-fast-forward merge on origin/main")

    monkeypatch.setattr("herdr_routines.runner.ensure_repo", failing_ensure_repo)

    job = make_job(tmp_path)
    assert job.repository is None
    # Simulate a pre-existing checkout so the reason maps to repo_sync_failed rather
    # than clone_failed (the latter is only reachable for repository:-managed jobs).
    (job.repo / ".git").mkdir(parents=True, exist_ok=True)
    client = FakeClient(settle_status="idle")
    monkeypatch.setenv("HERDR_PLUGIN_STATE_DIR", str(tmp_path / "state"))

    history_path = tmp_path / "state" / "history.jsonl"
    t0 = datetime.now(UTC).replace(microsecond=0)

    config = RoutinesConfig(jobs=(job,))
    run_tick(config, history_path, client=client, now=t0)  # type: ignore[arg-type]
    t1 = t0 + timedelta(minutes=1)
    outcome = run_tick(config, history_path, client=client, now=t1)  # type: ignore[arg-type]

    assert outcome.any_job_failed is True
    records = read_job(history_path, job.name)
    failed = [r for r in records if r.state == "failed"]
    assert len(failed) == 1
    assert failed[0].extra is not None
    assert failed[0].extra["reason"] == "repo_sync_failed"


# -- kind: pipeline dispatch (issue 026) ---------------------------------------------


def make_pipeline_job(tmp_path: Path, **overrides: Any) -> Job:
    job = make_job(
        tmp_path,
        name="nightly-pipeline",
        kind="pipeline",
        # PIPELINE_CATCH_UP_MINUTES, not 0 — schedule.decide()'s grace is a strict
        # `late <= grace`, and 0 would report MISSED for any nonzero tick-loop delay
        # (see config.PIPELINE_CATCH_UP_MINUTES's docstring for the incident).
        catch_up_minutes=PIPELINE_CATCH_UP_MINUTES,
        deadline_ms=25_200_000,
        prompt_file="docs/pipeline/orchestrator-prompt.md",
        prompt="",
    )
    return replace(job, **overrides)


class FakePipelineClient:
    """Enough of HerdrClient for the pipeline dispatch path: agent_statuses (the
    _live_agent_exists overlap guard) and notification_show (best-effort on failure)."""

    def __init__(self, statuses: dict[str, str] | None = None) -> None:
        self._statuses = statuses or {}
        self.notifications: list[tuple[str, str | None, str]] = []

    def agent_statuses(self) -> dict[str, str]:
        return dict(self._statuses)

    def notification_show(self, title, *, body=None, sound="none"):
        self.notifications.append((title, body, sound))


def test_tick_dispatches_pipeline_launch_before_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Launch-then-record: the `running` history record only appears once the launcher
    has confirmed exit 0. A failed launch must not wedge the job for the full deadline —
    it writes a terminal `failed` record instead."""
    monkeypatch.setenv("HERDR_PLUGIN_STATE_DIR", str(tmp_path / "state"))
    history_path = tmp_path / "state" / "history.jsonl"
    job = make_pipeline_job(tmp_path)
    (job.repo / ".git").mkdir(parents=True, exist_ok=True)
    config = RoutinesConfig(jobs=(job,))
    client = FakePipelineClient()

    calls: list[list[str]] = []

    def fake_launch(argv, *, timeout_s=30.0):
        calls.append(argv)
        return 0, "", ""

    patch_dispatch(monkeypatch, "launch_pipeline", fake_launch)

    t0 = datetime.now(UTC).replace(microsecond=0)
    run_tick(config, history_path, client=client, now=t0)  # type: ignore[arg-type]
    t1 = t0 + timedelta(minutes=1)
    outcome = run_tick(config, history_path, client=client, now=t1)  # type: ignore[arg-type]

    assert len(calls) == 1
    assert "systemd-run" in calls[0]
    assert "--run-id" in calls[0]
    assert outcome.summaries[0].startswith("nightly-pipeline: dispatched")
    records = read_job(history_path, job.name)
    running = [r for r in records if r.state == "running"]
    assert len(running) == 1
    assert running[0].extra is not None
    unit = running[0].extra["unit"]
    assert isinstance(unit, str)
    assert unit.startswith("herdr-pipeline-")


def test_a_pipeline_job_file_without_a_prompt_file_is_launched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No agent runs the pipeline as a whole, so its job file names no prompt, and the
    launcher is told nothing about one (issue 123)."""
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    jobs_dir = tmp_path / "jobs.d"
    jobs_dir.mkdir()
    (jobs_dir / "nightly-pipeline.yaml").write_text(
        f"cron: '* * * * *'\nkind: pipeline\nrepo: {repo}\n"
        "model: opencode/big-pickle\nagent_kind: opencode\ndeadline_ms: 25200000\n"
    )
    config = load_config_dir(jobs_dir)
    assert config.errors == ()
    history_path = tmp_path / "state" / "history.jsonl"
    calls: list[list[str]] = []

    def fake_launch(argv, *, timeout_s=30.0):
        calls.append(argv)
        return 0, "", ""

    patch_dispatch(monkeypatch, "launch_pipeline", fake_launch)

    t0 = datetime.now(UTC).replace(microsecond=0)
    run_tick(config, history_path, client=FakePipelineClient(), now=t0)  # type: ignore[arg-type]
    t1 = t0 + timedelta(minutes=1)
    run_tick(config, history_path, client=FakePipelineClient(), now=t1)  # type: ignore[arg-type]

    assert [r.state for r in read_job(history_path, "nightly-pipeline")][-1] == (
        "running"
    )
    (argv,) = calls
    assert not {
        "--agent-name",
        "--agent-kind",
        "--model",
        "--prompt-file",
        "--wait-timeout-ms",
    } & set(argv)


def test_pipeline_deadline_is_computed_by_tick_and_recorded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The run's deadline is launch time + deadline_ms, computed by tick, passed to the
    launcher and recorded in the `running` record (which the watchdog reads), rather than
    left to the orchestrator model (a fallback model wrote one a year off, 2026-09-28)."""
    monkeypatch.setenv("HERDR_PLUGIN_STATE_DIR", str(tmp_path / "state"))
    history_path = tmp_path / "state" / "history.jsonl"
    job = make_pipeline_job(tmp_path)
    (job.repo / ".git").mkdir(parents=True, exist_ok=True)
    config = RoutinesConfig(jobs=(job,))
    calls: list[list[str]] = []

    def fake_launch(argv, *, timeout_s=30.0):
        calls.append(argv)
        return 0, "", ""

    patch_dispatch(monkeypatch, "launch_pipeline", fake_launch)

    t0 = datetime.now(UTC).replace(microsecond=0)
    run_tick(config, history_path, client=FakePipelineClient(), now=t0)  # type: ignore[arg-type]
    t1 = t0 + timedelta(minutes=1)
    run_tick(config, history_path, client=FakePipelineClient(), now=t1)  # type: ignore[arg-type]

    expected = int(t1.timestamp()) + 25_200
    assert len(calls) == 1
    argv = calls[0]
    assert argv[argv.index("--deadline-epoch") + 1] == str(expected)
    running = [r for r in read_job(history_path, job.name) if r.state == "running"]
    assert running[0].extra is not None
    assert running[0].extra["deadline_epoch"] == expected


def test_pipeline_dispatches_despite_realistic_tick_delay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression for the bug PIPELINE_CATCH_UP_MINUTES exists to fix: tick samples every
    5 minutes and evaluates jobs sequentially under one lock, so a pipeline job can easily
    be evaluated 30+ minutes after its exact cron instant on an ordinary night (e.g. a
    slower gated job dispatched first). `catch_up_minutes: 0` would report MISSED here —
    schedule.decide()'s grace is a strict `late <= grace`, and late is essentially never
    exactly 0 for a sampled scheduler (see test_schedule.py's
    test_catch_up_zero_means_no_backfill_at_all). Must still dispatch."""
    monkeypatch.setenv("HERDR_PLUGIN_STATE_DIR", str(tmp_path / "state"))
    history_path = tmp_path / "state" / "history.jsonl"
    job = make_pipeline_job(tmp_path)
    (job.repo / ".git").mkdir(parents=True, exist_ok=True)
    config = RoutinesConfig(jobs=(job,))
    client = FakePipelineClient()
    patch_dispatch(monkeypatch, "launch_pipeline", lambda argv, **kw: (0, "", ""))

    t0 = datetime.now(UTC).replace(microsecond=0)
    run_tick(config, history_path, client=client, now=t0)  # type: ignore[arg-type]
    # A realistic same-night delay (well under PIPELINE_CATCH_UP_MINUTES=60, far beyond
    # the naive "must be within seconds" a grace of 0 would require).
    t_delayed = t0 + timedelta(minutes=35)
    outcome = run_tick(config, history_path, client=client, now=t_delayed)  # type: ignore[arg-type]
    assert outcome.summaries[0].startswith("nightly-pipeline: dispatched")


def test_tick_pipeline_launch_failure_writes_terminal_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HERDR_PLUGIN_STATE_DIR", str(tmp_path / "state"))
    history_path = tmp_path / "state" / "history.jsonl"
    job = make_pipeline_job(tmp_path)
    (job.repo / ".git").mkdir(parents=True, exist_ok=True)
    config = RoutinesConfig(jobs=(job,))
    client = FakePipelineClient()

    patch_dispatch(monkeypatch, "launch_pipeline", lambda argv, **kw: (1, "", "boom"))

    t0 = datetime.now(UTC).replace(microsecond=0)
    run_tick(config, history_path, client=client, now=t0)  # type: ignore[arg-type]
    t1 = t0 + timedelta(minutes=1)
    outcome = run_tick(config, history_path, client=client, now=t1)  # type: ignore[arg-type]

    assert outcome.any_job_failed is True
    records = read_job(history_path, job.name)
    assert [r.state for r in records if r.ts >= t1] == ["failed"]
    failed = next(r for r in records if r.state == "failed")
    assert failed.extra is not None
    assert failed.extra["reason"] == "launch_failed"
    assert client.notifications  # a failure must notify


def test_other_jobs_still_run_during_pipeline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The make-or-break concurrency claim: a oneshot tick must not wedge on the
    pipeline's dispatch — a plain job listed after it must still be evaluated and
    actually run in the same tick."""
    monkeypatch.setenv("HERDR_PLUGIN_STATE_DIR", str(tmp_path / "state"))
    history_path = tmp_path / "state" / "history.jsonl"

    pipeline_job = make_pipeline_job(tmp_path / "pipeline-repo")
    (pipeline_job.repo / ".git").mkdir(parents=True, exist_ok=True)
    plain_job = make_job(tmp_path / "plain-repo", name="plain")
    plain_job.repo.mkdir(parents=True, exist_ok=True)

    config = RoutinesConfig(jobs=(pipeline_job, plain_job))
    client = FakeFullClient(settle_status="idle")

    patch_dispatch(monkeypatch, "launch_pipeline", lambda argv, **kw: (0, "", ""))

    t0 = datetime.now(UTC).replace(microsecond=0)
    outcome1 = run_tick(config, history_path, client=client, now=t0)  # type: ignore[arg-type]
    assert set(outcome1.summaries) == {
        "nightly-pipeline: registered",
        "plain: registered",
    }

    t1 = t0 + timedelta(minutes=1)
    outcome2 = run_tick(config, history_path, client=client, now=t1)  # type: ignore[arg-type]
    summaries = dict(s.split(": ", 1) for s in outcome2.summaries)
    assert summaries["nightly-pipeline"].startswith("dispatched")
    assert summaries["plain"] == "done"  # reached execute_run despite the pipeline job


def test_pipeline_reconciles_ok_report_as_done(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HERDR_PLUGIN_STATE_DIR", str(tmp_path / "state"))
    history_path = tmp_path / "state" / "history.jsonl"
    job = make_pipeline_job(tmp_path)
    (job.repo / ".git").mkdir(parents=True, exist_ok=True)
    config = RoutinesConfig(jobs=(job,))
    client = FakePipelineClient()
    patch_dispatch(monkeypatch, "launch_pipeline", lambda argv, **kw: (0, "", ""))

    t0 = datetime.now(UTC).replace(microsecond=0)
    run_tick(config, history_path, client=client, now=t0)  # type: ignore[arg-type]
    t1 = t0 + timedelta(minutes=1)
    run_tick(config, history_path, client=client, now=t1)  # type: ignore[arg-type]

    records = read_job(history_path, job.name)
    running = next(r for r in records if r.state == "running")
    bare_run_id = running.run_id.removeprefix(f"{job.name}-")  # type: ignore[union-attr]
    report_path = tmp_path / "state" / "reports" / f"pipeline-{bare_run_id}.md"
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text("# report\n\n## Outcome: ok\n")

    t2 = t0 + timedelta(minutes=2)
    outcome3 = run_tick(config, history_path, client=client, now=t2)  # type: ignore[arg-type]
    assert outcome3.summaries == ("nightly-pipeline: done",)
    records = read_job(history_path, job.name)
    assert [r.state for r in records[-1:]] == ["done"]


def test_pipeline_report_guard_partial_tolerant(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Three reconcile cases off a report body: missing -> stays in flight until the
    deadline+grace bound trips; watchdog marker -> failed watchdog_killed; partial
    (deadline exceeded) -> failed but tolerated (not silently green)."""
    monkeypatch.setenv("HERDR_PLUGIN_STATE_DIR", str(tmp_path / "state"))
    history_path = tmp_path / "state" / "history.jsonl"
    job = make_pipeline_job(tmp_path)
    (job.repo / ".git").mkdir(parents=True, exist_ok=True)
    config = RoutinesConfig(jobs=(job,))
    client = FakePipelineClient()
    patch_dispatch(monkeypatch, "launch_pipeline", lambda argv, **kw: (0, "", ""))

    t0 = datetime.now(UTC).replace(microsecond=0)
    run_tick(config, history_path, client=client, now=t0)  # type: ignore[arg-type]
    t1 = t0 + timedelta(minutes=1)
    run_tick(config, history_path, client=client, now=t1)  # type: ignore[arg-type]
    running = next(r for r in read_job(history_path, job.name) if r.state == "running")
    bare_run_id = running.run_id.removeprefix(f"{job.name}-")  # type: ignore[union-attr]
    report_path = tmp_path / "state" / "reports" / f"pipeline-{bare_run_id}.md"

    # No report yet, well within the deadline+grace window -> stays in flight, not failed.
    t_soon = t1 + timedelta(minutes=5)
    outcome_soon = run_tick(config, history_path, client=client, now=t_soon)  # type: ignore[arg-type]
    assert outcome_soon.summaries == (
        f"nightly-pipeline: in flight ({running.run_id})",
    )

    # Watchdog wrote its marker before tick's own bound trips.
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text("## Outcome: failed (watchdog killed)\n")
    t_watchdog = t1 + timedelta(minutes=10)
    outcome_watchdog = run_tick(config, history_path, client=client, now=t_watchdog)  # type: ignore[arg-type]
    assert outcome_watchdog.summaries == ("nightly-pipeline: failed (watchdog_killed)",)
    assert outcome_watchdog.any_job_failed is True


def test_pipeline_partial_deadline_report_is_tolerated_but_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HERDR_PLUGIN_STATE_DIR", str(tmp_path / "state"))
    history_path = tmp_path / "state" / "history.jsonl"
    job = make_pipeline_job(tmp_path)
    (job.repo / ".git").mkdir(parents=True, exist_ok=True)
    config = RoutinesConfig(jobs=(job,))
    client = FakePipelineClient()
    patch_dispatch(monkeypatch, "launch_pipeline", lambda argv, **kw: (0, "", ""))

    t0 = datetime.now(UTC).replace(microsecond=0)
    run_tick(config, history_path, client=client, now=t0)  # type: ignore[arg-type]
    t1 = t0 + timedelta(minutes=1)
    run_tick(config, history_path, client=client, now=t1)  # type: ignore[arg-type]
    running = next(r for r in read_job(history_path, job.name) if r.state == "running")
    bare_run_id = running.run_id.removeprefix(f"{job.name}-")  # type: ignore[union-attr]
    report_path = tmp_path / "state" / "reports" / f"pipeline-{bare_run_id}.md"
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text("## Outcome: partial (deadline exceeded)\n")

    t2 = t1 + timedelta(minutes=1)
    outcome = run_tick(config, history_path, client=client, now=t2)  # type: ignore[arg-type]
    assert outcome.summaries == ("nightly-pipeline: failed (partial_deadline)",)
    assert outcome.any_job_failed is True


def test_pipeline_quota_exhausted_report_is_classified(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """pipeline-launch.sh's quota-exhaustion stub (`## Outcome: failed
    (quota_exhausted)`) must reconcile to reason=quota_exhausted, not the generic
    orchestrator_failed catch-all — that reason is what gates the fallback_model retry
    below."""
    monkeypatch.setenv("HERDR_PLUGIN_STATE_DIR", str(tmp_path / "state"))
    history_path = tmp_path / "state" / "history.jsonl"
    job = make_pipeline_job(tmp_path)
    (job.repo / ".git").mkdir(parents=True, exist_ok=True)
    config = RoutinesConfig(jobs=(job,))
    client = FakePipelineClient()
    patch_dispatch(monkeypatch, "launch_pipeline", lambda argv, **kw: (0, "", ""))

    t0 = datetime.now(UTC).replace(microsecond=0)
    run_tick(config, history_path, client=client, now=t0)  # type: ignore[arg-type]
    t1 = t0 + timedelta(minutes=1)
    run_tick(config, history_path, client=client, now=t1)  # type: ignore[arg-type]
    running = next(r for r in read_job(history_path, job.name) if r.state == "running")
    bare_run_id = running.run_id.removeprefix(f"{job.name}-")  # type: ignore[union-attr]
    report_path = tmp_path / "state" / "reports" / f"pipeline-{bare_run_id}.md"
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text("## Outcome: failed (quota_exhausted)\n")

    t2 = t1 + timedelta(minutes=1)
    outcome = run_tick(config, history_path, client=client, now=t2)  # type: ignore[arg-type]
    assert outcome.summaries == ("nightly-pipeline: failed (quota_exhausted)",)
    assert outcome.any_job_failed is True


@pytest.mark.parametrize(
    "fallback_model", [None, "fallback-model"], ids=["no-fallback", "fallback"]
)
def test_pipeline_quota_exhausted_is_terminal_even_with_a_fallback_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fallback_model: str | None
) -> None:
    """A pipeline's fallback is per stage, inside `pipeline_run`, so a quota_exhausted
    report means it was already tried. The run-level relaunch this replaced could not
    reach the stage models — the launcher ignores `--model` — and only reran the night
    on the same exhausted ones."""
    monkeypatch.setenv("HERDR_PLUGIN_STATE_DIR", str(tmp_path / "state"))
    history_path = tmp_path / "state" / "history.jsonl"
    job = make_pipeline_job(tmp_path, fallback_model=fallback_model)
    (job.repo / ".git").mkdir(parents=True, exist_ok=True)
    config = RoutinesConfig(jobs=(job,))
    client = FakePipelineClient()
    launches: list[list[str]] = []

    def fake_launch(argv, *, timeout_s=30.0):
        launches.append(argv)
        return 0, "", ""

    patch_dispatch(monkeypatch, "launch_pipeline", fake_launch)

    t0 = datetime.now(UTC).replace(microsecond=0)
    run_tick(config, history_path, client=client, now=t0)  # type: ignore[arg-type]
    t1 = t0 + timedelta(minutes=1)
    run_tick(config, history_path, client=client, now=t1)  # type: ignore[arg-type]
    running = next(r for r in read_job(history_path, job.name) if r.state == "running")
    bare_run_id = running.run_id.removeprefix(f"{job.name}-")  # type: ignore[union-attr]
    report_path = tmp_path / "state" / "reports" / f"pipeline-{bare_run_id}.md"
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text("## Outcome: failed (quota_exhausted)\n")

    t2 = t1 + timedelta(minutes=1)
    outcome = run_tick(config, history_path, client=client, now=t2)  # type: ignore[arg-type]
    assert outcome.summaries == ("nightly-pipeline: failed (quota_exhausted)",)
    assert len(launches) == 1  # only the primary — no relaunch


def _dispatch_pipeline_and_get_run_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Any, Any, Any, str, Path]:
    """Dispatch a pipeline job to the `running` state and return
    (config, client, history_path, bare_run_id, worktrees_root)."""
    monkeypatch.setenv("HERDR_PLUGIN_STATE_DIR", str(tmp_path / "state"))
    history_path = tmp_path / "state" / "history.jsonl"
    job = make_pipeline_job(tmp_path)
    (job.repo / ".git").mkdir(parents=True, exist_ok=True)
    config = RoutinesConfig(jobs=(job,))
    client = FakePipelineClient()
    patch_dispatch(monkeypatch, "launch_pipeline", lambda argv, **kw: (0, "", ""))
    worktrees_root = tmp_path / "worktrees"
    patch_dispatch(monkeypatch, "default_worktrees_root", lambda: worktrees_root)

    t0 = datetime.now(UTC).replace(microsecond=0)
    run_tick(config, history_path, client=client, now=t0)  # type: ignore[arg-type]
    run_tick(config, history_path, client=client, now=t0 + timedelta(minutes=1))  # type: ignore[arg-type]
    running = next(r for r in read_job(history_path, job.name) if r.state == "running")
    bare_run_id = running.run_id.removeprefix(f"{job.name}-")  # type: ignore[union-attr]
    return config, client, history_path, bare_run_id, worktrees_root


def _write_state_json(
    worktrees_root: Path,
    bare_run_id: str,
    stage_sessions: dict,
    *,
    mtime: float | None = None,
) -> Path:
    d = worktrees_root / f"auto-pipeline-{bare_run_id}"
    d.mkdir(parents=True, exist_ok=True)
    p = d / "state.json"
    p.write_text(
        json.dumps(
            {
                "run_id": bare_run_id,
                "current_stage": 7,
                "stage_sessions": stage_sessions,
            }
        )
    )
    if mtime is not None:
        os.utime(p, (mtime, mtime))
    return p


def test_pipeline_done_report_downgraded_when_stage_sessions_faked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config, client, history_path, bare_run_id, wt = _dispatch_pipeline_and_get_run_id(
        tmp_path, monkeypatch
    )
    report = tmp_path / "state" / "reports" / f"pipeline-{bare_run_id}.md"
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text("## Outcome: ok\n")
    _write_state_json(
        wt,
        bare_run_id,
        {
            "1": "ses_f87fc2c5_fake1",
            "2": "ses_f87fc2c5_fake2",
            "3": "ses_f87fc2c5_fake3",
        },
    )

    t = datetime.now(UTC).replace(microsecond=0) + timedelta(minutes=2)
    outcome = run_tick(config, history_path, client=client, now=t)
    assert outcome.summaries == (
        "nightly-pipeline: failed (stage_independence_unverified)",
    )
    assert outcome.any_job_failed is True
    assert read_job(history_path, "nightly-pipeline")[-1].state == "failed"


def test_pipeline_done_report_trusted_when_state_json_absent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A human may gc the orchestrator worktree — no state.json must not turn a clean
    'ok' report red."""
    config, client, history_path, bare_run_id, _wt = _dispatch_pipeline_and_get_run_id(
        tmp_path, monkeypatch
    )
    report = tmp_path / "state" / "reports" / f"pipeline-{bare_run_id}.md"
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text("## Outcome: ok\n")

    t = datetime.now(UTC).replace(microsecond=0) + timedelta(minutes=2)
    outcome = run_tick(config, history_path, client=client, now=t)
    assert outcome.summaries == ("nightly-pipeline: done",)


# -- a pipeline run across a host reboot (issue 107) ----------------------------------

_REAL_STAGE_SESSIONS = {
    "1": "ses_a1b2c3d4e5f6a1b2c3d4e5f6a1",
    "2": "ses_b1b2c3d4e5f6a1b2c3d4e5f6b2",
    "3": "ses_c1b2c3d4e5f6a1b2c3d4e5f6c3",
}


class RebootPipelineClient(FakePipelineClient):
    """Adds the pane lookups the watchdog makes; no agent survived the reboot."""

    def agent_panes_by_status(self) -> dict[str, tuple[str, str]]:
        return {}


class _RebootedHost:
    """A dispatched pipeline run on a host that went down for `outage` and came back 5
    minutes ago. Real `run_tick` and `run_watchdog`; only herdr, systemd and the boot
    time are faked."""

    def __init__(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        *,
        outage: timedelta = timedelta(minutes=30),
        manual: bool = False,
        resume_count: int = 0,
        **job_overrides: Any,
    ) -> None:
        monkeypatch.setenv("HERDR_PLUGIN_STATE_DIR", str(tmp_path / "state"))
        self._monkeypatch = monkeypatch
        self.history = tmp_path / "state" / "history.jsonl"
        self.reports = tmp_path / "state" / "reports"
        self.job = make_pipeline_job(tmp_path, **job_overrides)
        (self.job.repo / ".git").mkdir(parents=True, exist_ok=True)
        self.config = RoutinesConfig(jobs=(self.job,))
        self.client = RebootPipelineClient()
        self.launches: list[list[str]] = []
        self.resumes: list[list[str]] = []
        self.now = datetime.now(UTC).replace(microsecond=0)
        self.boot = self.now - timedelta(minutes=5)
        self._heartbeats = tmp_path / "heartbeats"
        # Where `_isolate_pipeline_worktrees_root` points the tick.
        self._worktrees = tmp_path / "home" / ".herdr" / "worktrees" / "herdr-routines"

        def launch(argv: list[str], **_kwargs: Any) -> tuple[int, str, str]:
            self.launches.append(argv)
            return 0, "", ""

        def resume(argv: list[str], **_kwargs: Any) -> tuple[int, str, str]:
            self.resumes.append(argv)
            return 0, "", ""

        patch_dispatch(monkeypatch, "launch_pipeline", launch)
        patch_dispatch(monkeypatch, "system_boot_epoch", self.boot.timestamp)
        monkeypatch.setattr(pipeline_watchdog, "launch_resume", resume)
        self.unit_is_active(False)  # it died with the host

        last_state_write = self.boot - outage
        launched_at = last_state_write - timedelta(minutes=15)
        self.tick(launched_at - timedelta(minutes=1))  # registers the job
        if manual:
            self.manual_run(launched_at)
        else:
            self.tick(launched_at)
        running = next(
            r for r in read_job(self.history, self.job.name) if r.state == "running"
        )
        assert running.run_id is not None
        self.run_id = running.run_id
        self.bare_run_id = running.run_id.removeprefix(f"{self.job.name}-")

        # What `pipeline-prepare` writes, where it writes it (the shared worktree).
        worktree = self._worktrees / f"auto-pipeline-{self.bare_run_id}"
        worktree.mkdir(parents=True)
        state_path = worktree / "state.json"
        state_path.write_text(
            json.dumps(
                {
                    "run_id": self.bare_run_id,
                    "current_stage": 3,
                    "deadline_epoch": int(
                        (launched_at + timedelta(hours=7)).timestamp()
                    ),
                    "repo_parent": str(self.job.repo),
                    "resume_count": resume_count,
                    "artifact_paths": {"report": str(self._report_path())},
                    "stage_sessions": _REAL_STAGE_SESSIONS,
                }
            )
        )
        os.utime(state_path, (last_state_write.timestamp(),) * 2)

    def _report_path(self) -> Path:
        return self.reports / f"pipeline-{self.bare_run_id}.md"

    def unit_is_active(self, active: bool) -> None:
        patch_dispatch(self._monkeypatch, "pipeline_unit_active", lambda run_id: active)
        self._monkeypatch.setattr(
            pipeline_watchdog, "pipeline_unit_active", lambda run_id: active
        )

    def tick(self, at: datetime) -> tuple[str, ...]:
        return run_tick(self.config, self.history, client=self.client, now=at).summaries  # type: ignore[arg-type]

    def watchdog(self, at: datetime) -> list[bool]:
        """One sweep; `resumed` of each action it took."""
        actions = pipeline_watchdog.run_watchdog(
            client=self.client,  # type: ignore[arg-type]
            worktrees_root=self._worktrees,
            reports_dir=self.reports,
            heartbeat_dir=self._heartbeats,
            history_path=self.history,
            now=at,
            boot_epoch=self.boot.timestamp(),
        )
        return [action.resumed for action in actions]

    def manual_run(self, at: datetime) -> DispatchOutcome:
        return tick_module.dispatch_manual_occurrence(
            self.job,
            self.history,
            Occurrence(
                make_run_id(self.job.name, at), HistoryExtra(trigger=TRIGGER_MANUAL)
            ),
            client=self.client,  # type: ignore[arg-type]
            now=at,
        )

    def finish(self, outcome: str = "ok") -> None:
        self.reports.mkdir(parents=True, exist_ok=True)
        self._report_path().write_text(f"## Outcome: {outcome}\n")

    def records(self) -> list[tuple[str, str | None, object]]:
        return [
            (r.state, r.run_id, (r.extra or {}).get("reason"))
            for r in read_job(self.history, self.job.name)
        ]


def _report_of(host: _RebootedHost, content: bytes) -> None:
    host.reports.mkdir(parents=True, exist_ok=True)
    (host.reports / f"pipeline-{host.bare_run_id}.md").write_bytes(content)


def test_a_blank_report_leaves_the_run_in_flight(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The tick does not close on a blank file, so the watchdog must not read the run as
    over either: nobody would ever finish it."""
    host = _RebootedHost(tmp_path, monkeypatch)
    _report_of(host, b"\n")

    assert host.tick(host.now) == (f"nightly-pipeline: in flight ({host.run_id})",)
    assert host.watchdog(host.now + timedelta(seconds=1)) == [True]


def test_a_report_that_cannot_be_decoded_is_not_resumed_over(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    host = _RebootedHost(tmp_path, monkeypatch)
    _report_of(host, b"## Outcome: ok \xff\xfe\n")

    assert host.tick(host.now) == (f"nightly-pipeline: in flight ({host.run_id})",)
    assert host.watchdog(host.now + timedelta(seconds=1)) == []


@pytest.mark.parametrize(
    "outage",
    [timedelta(minutes=30), timedelta(hours=10)],
    ids=["short_outage", "past_stale_deadline"],
)
@pytest.mark.parametrize("order", ["tick_first", "watchdog_first"])
def test_reboot_gives_the_same_history_whichever_timer_fires_first(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    order: str,
    outage: timedelta,
) -> None:
    host = _RebootedHost(tmp_path, monkeypatch, outage=outage)

    if order == "tick_first":
        assert host.tick(host.now) == (f"nightly-pipeline: in flight ({host.run_id})",)
    assert host.watchdog(host.now + timedelta(seconds=1)) == [True]
    host.unit_is_active(True)

    # While the resumed run is live, self-update waits and a manual run is refused.
    later = host.now + timedelta(minutes=10)
    assert host.tick(later) == ("nightly-pipeline: skipped (already running)",)
    assert pipeline_run_open(host.config, host.history) == "nightly-pipeline"
    launched = len(host.launches)
    assert host.manual_run(later).refusal == "already_running"
    assert len(host.launches) == launched

    host.finish()
    assert host.tick(host.now + timedelta(minutes=15)) == ("nightly-pipeline: done",)

    assert host.records() == [
        ("registered", None, None),
        ("running", host.run_id, None),
        ("running", host.run_id, None),
        ("skipped", None, "already_running"),
        ("done", host.run_id, None),
    ]
    assert len(host.resumes) == 1
    assert [t for t, _, _ in host.client.notifications if "failed" in t] == []


def test_reboot_the_watchdog_gives_up_on_is_recorded_from_its_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    host = _RebootedHost(tmp_path, monkeypatch, resume_count=1)

    assert host.tick(host.now) == (f"nightly-pipeline: in flight ({host.run_id})",)
    assert host.watchdog(host.now + timedelta(seconds=1)) == [False]
    assert host.tick(host.now + timedelta(minutes=5)) == (
        "nightly-pipeline: failed (watchdog_killed)",
    )

    assert [r for r in host.records() if r[0] == "failed"] == [
        ("failed", host.run_id, "watchdog_killed")
    ]
    assert host.resumes == []
    # One message for the one ending: the watchdog leaves it to the tick (issue 113).
    assert [body for _, body, _ in host.client.notifications] == [
        f"watchdog_killed; see {host.reports}/pipeline-{host.bare_run_id}.md"
    ]


def test_reboot_without_a_watchdog_ends_as_no_report_and_is_never_resumed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The stale deadline stays as the backstop, held for an hour after boot so the
    watchdog gets to act first."""
    host = _RebootedHost(tmp_path, monkeypatch, outage=timedelta(hours=10))

    assert host.tick(host.boot + timedelta(minutes=59)) == (
        f"nightly-pipeline: in flight ({host.run_id})",
    )
    assert host.tick(host.boot + timedelta(minutes=61)) == (
        "nightly-pipeline: failed (no_report)",
    )
    assert host.watchdog(host.boot + timedelta(minutes=62)) == [False]
    assert host.resumes == []
    assert [body for _, body, _ in host.client.notifications] == ["no_report"]


@pytest.mark.parametrize(
    ("report", "ending"),
    [("failed (launch_failed)", "launch_failed"), (None, "no_report")],
    ids=["report", "no-report"],
)
def test_a_disabled_pipeline_job_still_ends_its_open_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    report: str | None,
    ending: str,
) -> None:
    """`herdr-routines run` starts disabled jobs too, and the tick sends the only message.
    Nothing else happens: no retry marker and no launch."""
    host = _RebootedHost(
        tmp_path,
        monkeypatch,
        outage=timedelta(hours=10),
        retry_attempts=1,
        retry_on=("launch_failed", "no_report"),
    )
    host.config = RoutinesConfig(jobs=(replace(host.job, enabled=False),))
    if report is not None:
        host.finish(report)
    launched = len(host.launches)

    later = host.boot + timedelta(minutes=61)
    assert host.tick(later) == (f"nightly-pipeline: failed ({ending})",)
    assert host.tick(later + timedelta(days=1)) == ()

    states = [state for state, _, _ in host.records()]
    assert states == ["registered", "running", "failed"]
    assert len(host.launches) == launched
    assert len(host.client.notifications) == 1


def test_reboot_resumes_a_manual_run_with_its_markers_and_trigger(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    markers = ("out of credits", "rate limit reached")
    host = _RebootedHost(tmp_path, monkeypatch, manual=True, failure_markers=markers)

    assert host.watchdog(host.now) == [True]
    (argv,) = host.resumes
    assert [argv[i + 1] for i, a in enumerate(argv) if a == "--failure-marker"] == list(
        markers
    )
    host.unit_is_active(True)

    host.finish()
    done_at = host.now + timedelta(minutes=15)
    assert host.tick(done_at) == ("nightly-pipeline: done",)
    # The resumed run is still a manual one, so it did not use up a cron occurrence.
    (summary,) = host.tick(done_at + timedelta(seconds=1))
    assert summary.startswith("nightly-pipeline: dispatched")


def _markers_pipeline_run_scans_for(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, launcher_argv: list[str]
) -> tuple[str, ...]:
    """What `pipeline-run` watches for, given the `--failure-marker` flags of a
    `pipeline-launch.sh` command line the tick built. The launcher forwards them as they
    are (test_pipeline_launch_sh)."""
    flags = [
        part
        for i, arg in enumerate(launcher_argv)
        if arg == "--failure-marker"
        for part in (arg, launcher_argv[i + 1])
    ]
    monkeypatch.setenv("HERDR_PLUGIN_CONFIG_DIR", str(tmp_path / "no-config"))
    seen: list[tuple[str, ...]] = []

    def run_pipeline(
        *, failure_markers: tuple[str, ...], **_kwargs: object
    ) -> SimpleNamespace:
        seen.append(failure_markers)
        return SimpleNamespace(outcome="ok")

    monkeypatch.setattr(cli, "run_pipeline", run_pipeline)
    paths = ["--state-json", "--report", "--prompts-dir"]
    argv = ["pipeline-run", "--run-id", "20261224T020000Z"]
    for flag in paths:
        argv += [flag, str(tmp_path / flag.strip("-"))]
    assert cli.main([*argv, *flags]) == 0
    (markers,) = seen
    return markers


@pytest.mark.parametrize(
    ("configured", "scanned_for"),
    [
        ((), ()),
        (None, DEFAULT_FAILURE_MARKERS),
        (("out of credits",), ("out of credits",)),
    ],
    ids=["empty_list_turns_it_off", "unset_means_defaults", "configured"],
)
def test_pipeline_launch_and_resume_scan_for_the_jobs_failure_markers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    configured: tuple[str, ...] | None,
    scanned_for: tuple[str, ...],
) -> None:
    """`failure_markers: []` used to reach `pipeline-run` as no flag at all, which it
    reads as "use the defaults", so a pipeline could not turn the quota scan off."""
    host = _RebootedHost(tmp_path, monkeypatch, failure_markers=configured)
    assert host.watchdog(host.now) == [True]

    (launch,) = host.launches
    (resume,) = host.resumes
    assert _markers_pipeline_run_scans_for(monkeypatch, tmp_path, launch) == scanned_for
    assert _markers_pipeline_run_scans_for(monkeypatch, tmp_path, resume) == scanned_for


@pytest.mark.parametrize(
    ("manual", "retry_attempts_scheduled"),
    [(True, []), (False, [1])],
    ids=["manual", "cron"],
)
def test_reboot_resumed_run_that_fails_retries_only_if_cron_started_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    manual: bool,
    retry_attempts_scheduled: list[int],
) -> None:
    host = _RebootedHost(
        tmp_path,
        monkeypatch,
        manual=manual,
        retry_attempts=1,
        retry_on=("repo_sync_failed",),
    )

    assert host.tick(host.now) == (f"nightly-pipeline: in flight ({host.run_id})",)
    assert host.watchdog(host.now + timedelta(seconds=1)) == [True]
    host.unit_is_active(True)
    host.finish("failed (repo_sync_failed)")
    assert host.tick(host.now + timedelta(minutes=15)) == (
        "nightly-pipeline: failed (repo_sync_failed)",
    )

    records = read_job(host.history, host.job.name)
    assert [r.run_id for r in records if r.state == "failed"] == [host.run_id]
    assert [
        (r.extra or {}).get("attempt") for r in records if r.state == "scheduled"
    ] == retry_attempts_scheduled


def test_pipeline_skipped_while_agent_live(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Once dispatched, a live `rt-<name>` orchestrator agent — not merely an open
    history record — is what makes the next tick skip rather than re-reconcile."""
    monkeypatch.setenv("HERDR_PLUGIN_STATE_DIR", str(tmp_path / "state"))
    history_path = tmp_path / "state" / "history.jsonl"
    job = make_pipeline_job(tmp_path)
    (job.repo / ".git").mkdir(parents=True, exist_ok=True)
    config = RoutinesConfig(jobs=(job,))
    client = FakePipelineClient()
    patch_dispatch(monkeypatch, "launch_pipeline", lambda argv, **kw: (0, "", ""))

    t0 = datetime.now(UTC).replace(microsecond=0)
    run_tick(config, history_path, client=client, now=t0)  # type: ignore[arg-type]
    t1 = t0 + timedelta(minutes=1)
    dispatched = run_tick(config, history_path, client=client, now=t1)  # type: ignore[arg-type]
    assert dispatched.summaries[0].startswith("nightly-pipeline: dispatched")

    client._statuses[job.agent_name] = "working"
    t2 = t1 + timedelta(minutes=1)
    outcome = run_tick(config, history_path, client=client, now=t2)  # type: ignore[arg-type]
    assert outcome.summaries == ("nightly-pipeline: skipped (already running)",)


def test_tick_pipeline_overlap_guard_survives_without_orchestrator_agent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Issue 056 phase B removed the orchestrator agent, which is exactly the agent
    `pipeline-launch.sh` documented the overlap guard as depending on: with no
    `rt-<name>` agent registered, `_live_agent_exists` can never fire again and a
    second night launches on top of a live one. The guard has to be re-anchored on the
    thing that still exists — a `state.json` with no terminal report yet."""
    monkeypatch.setenv("HERDR_PLUGIN_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    history_path = tmp_path / "state" / "history.jsonl"
    job = make_pipeline_job(tmp_path)
    (job.repo / ".git").mkdir(parents=True, exist_ok=True)
    config = RoutinesConfig(jobs=(job,))
    # No orchestrator agent exists any more: `agent_statuses` has nothing to find.
    client = FakePipelineClient()
    patch_dispatch(monkeypatch, "launch_pipeline", lambda argv, **kw: (0, "", ""))

    t0 = datetime.now(UTC).replace(microsecond=0)
    run_tick(config, history_path, client=client, now=t0)  # type: ignore[arg-type]
    t1 = t0 + timedelta(minutes=1)
    dispatched = run_tick(config, history_path, client=client, now=t1)  # type: ignore[arg-type]
    assert dispatched.summaries[0].startswith("nightly-pipeline: dispatched")

    running = next(r for r in read_job(history_path, job.name) if r.state == "running")
    bare_run_id = str(running.run_id).removeprefix(f"{job.name}-")
    state_path = (
        Path(tmp_path / "home" / ".herdr" / "worktrees" / "herdr-routines")
        / f"auto-pipeline-{bare_run_id}"
        / "state.json"
    )
    state_path.parent.mkdir(parents=True)
    state_path.write_text(
        json.dumps(
            {
                "run_id": bare_run_id,
                "current_stage": 3,
                "pr_number": None,
                "deadline_epoch": int(t1.timestamp()) + 25_200,
                "feature_source": "docs/process/issues/056-x.md",
                "artifact_paths": {"report": str(tmp_path / "nope.md")},
                "stage_sessions": {},
            }
        )
    )

    t2 = t1 + timedelta(minutes=1)
    outcome = run_tick(config, history_path, client=client, now=t2)  # type: ignore[arg-type]
    assert outcome.summaries == ("nightly-pipeline: skipped (already running)",)
    # The run is still in flight: nothing was reconciled away while it lived.
    assert read_job(history_path, job.name)[-1].state == "running"


def _stalled_pipeline_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[RoutinesConfig, FakePipelineClient, Path, str, datetime]:
    """A dispatched pipeline run a day past its deadline with no heartbeat log and no
    report: `is_stalled` calls it dead. Returns the config, client, history path, the run's
    bare id and the tick time to run the next tick at."""
    monkeypatch.setenv("HERDR_PLUGIN_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    patch_dispatch(
        monkeypatch, "default_heartbeat_dir", lambda: tmp_path / "no-heartbeats"
    )
    history_path = tmp_path / "state" / "history.jsonl"
    job = make_pipeline_job(tmp_path)
    (job.repo / ".git").mkdir(parents=True, exist_ok=True)
    config = RoutinesConfig(jobs=(job,))
    client = FakePipelineClient()
    patch_dispatch(monkeypatch, "launch_pipeline", lambda argv, **kw: (0, "", ""))

    t0 = datetime.now(UTC).replace(microsecond=0)
    run_tick(config, history_path, client=client, now=t0)  # type: ignore[arg-type]
    t1 = t0 + timedelta(minutes=1)
    run_tick(config, history_path, client=client, now=t1)  # type: ignore[arg-type]
    running = next(r for r in read_job(history_path, job.name) if r.state == "running")
    bare_run_id = str(running.run_id).removeprefix(f"{job.name}-")
    state_path = (
        tmp_path
        / "home"
        / ".herdr"
        / "worktrees"
        / "herdr-routines"
        / f"auto-pipeline-{bare_run_id}"
        / "state.json"
    )
    state_path.parent.mkdir(parents=True)
    state_path.write_text(
        json.dumps(
            {
                "run_id": bare_run_id,
                "current_stage": 3,
                "deadline_epoch": int(t1.timestamp()) + 25_200,
                "artifact_paths": {"report": str(tmp_path / "nope.md")},
                "stage_sessions": {},
            }
        )
    )
    return config, client, history_path, bare_run_id, t1 + timedelta(days=1)


def test_pipeline_guard_ignores_a_stalled_in_flight_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A run hard-killed before it wrote its report leaves a `state.json` with no report
    in a worktree nothing GCs. The overlap guard must not read that as in flight forever:
    once the run is past deadline + grace with a quiet heartbeat (the watchdog's own
    `is_stalled` rule) and its systemd unit is gone, it stops blocking the pipeline."""
    config, client, history_path, bare_run_id, t2 = _stalled_pipeline_run(
        tmp_path, monkeypatch
    )
    queried: list[str] = []

    def unit_gone(run_id: str) -> bool:
        queried.append(run_id)
        return False

    patch_dispatch(monkeypatch, "pipeline_unit_active", unit_gone)

    outcome = run_tick(config, history_path, client=client, now=t2)  # type: ignore[arg-type]
    assert outcome.summaries != ("nightly-pipeline: skipped (already running)",)
    assert queried == [bare_run_id]


@pytest.mark.parametrize("unit_active", [True, None])
def test_pipeline_guard_blocks_a_stalled_run_whose_unit_is_live_or_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, unit_active: bool | None
) -> None:
    """A resumed run keeps tick's old recorded deadline, so a live but quiet one reads as
    stalled. An active systemd unit (or one that can't be queried) means it may still be
    running: a second night must not launch on top of it."""
    config, client, history_path, _bare_run_id, t2 = _stalled_pipeline_run(
        tmp_path, monkeypatch
    )
    patch_dispatch(monkeypatch, "pipeline_unit_active", lambda run_id: unit_active)

    outcome = run_tick(config, history_path, client=client, now=t2)  # type: ignore[arg-type]
    assert outcome.summaries == ("nightly-pipeline: skipped (already running)",)


def test_pipeline_guard_does_not_query_systemd_for_a_healthy_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unit liveness is only the tie-breaker for a run `is_stalled` already flagged."""
    config, client, history_path, _bare_run_id, t2 = _stalled_pipeline_run(
        tmp_path, monkeypatch
    )

    def fail(run_id: str) -> bool:
        raise AssertionError("systemd queried for a run that is not stalled")

    patch_dispatch(monkeypatch, "pipeline_unit_active", fail)

    # One minute after dispatch: deadline hours away, so the run is not stalled.
    t_healthy = t2 - timedelta(days=1) + timedelta(minutes=1)
    outcome = run_tick(config, history_path, client=client, now=t_healthy)  # type: ignore[arg-type]
    assert outcome.summaries == ("nightly-pipeline: skipped (already running)",)


# ---------------------------------------------------------------------------
# Issue 036: worktree collision, dropped reason/error, agent-name builders
# ---------------------------------------------------------------------------


def _git(*args: str, cwd: Path) -> None:
    proc = subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, check=False
    )
    assert proc.returncode == 0, proc.stderr


class FakeFixWorkerClient:
    """Enough of HerdrClient for `_dispatch_fix_worker` to run end-to-end. Records the
    cwd of the pane it created so tests can assert which worktree the fix worker actually
    ran in."""

    def __init__(self, *, settle_status: str = "idle") -> None:
        self.settle_status = settle_status
        self.tab_create_cwd: str | None = None

    def tab_create(self, *, cwd, label=None):
        self.tab_create_cwd = cwd
        return "w1:p1"

    def agent_start(
        self, *, name, kind, pane_id, start_timeout_ms, model=None, session_id=None
    ):
        pass

    def agent_interactive_ready(self, target):
        return True

    def agent_prompt_wait_with_watchdog(
        self, *, target, text, timeout_ms, poll_interval_s=30.0, on_poll=None
    ):
        return self.settle_status

    def agent_read_visible(self, target, *, lines=200):
        return ""

    def pane_close(self, pane_id):
        pass

    def agent_statuses(self) -> dict[str, str]:
        return {}


def make_fix_worker_job(tmp_path: Path, **overrides: Any) -> Job:
    job = Job(
        name="auto-fix-prs",
        enabled=True,
        cron="* * * * *",
        repo=tmp_path / "repo",
        workspace="worktree",
        base="main",
        agent_kind="claude",
        model=None,
        prompt="fix it. report to $ROUTINE_REPORT",
        timeout_ms=5_000,
        start_timeout_ms=30_000,
        catch_up_minutes=120,
        timezone="UTC",
        on_missed="log",
    )
    return replace(job, **overrides)


def _init_repo_with_branch(tmp_path: Path, *, branch: str) -> Path:
    """A minimal local repo with a second branch, mirroring what the pipeline
    orchestrator produces: `main` plus `branch`, both with at least one commit."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git("init", "-b", "main", cwd=repo)
    _git("config", "user.email", "test@example.com", cwd=repo)
    _git("config", "user.name", "Test", cwd=repo)
    (repo / "README.md").write_text("hello\n")
    _git("add", "README.md", cwd=repo)
    _git("commit", "-m", "initial", cwd=repo)
    _git("checkout", "-b", branch, cwd=repo)
    (repo / "fix.txt").write_text("fix\n")
    _git("add", "fix.txt", cwd=repo)
    _git("commit", "-m", "pr commit", cwd=repo)
    _git("checkout", "main", cwd=repo)
    return repo


def test_dispatch_reuses_existing_worktree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Acceptance criterion 1 (issue 036): a PR whose head branch is already checked
    out in another worktree — exactly what happens for every pipeline-authored PR,
    since the orchestrator deliberately retains its worktree — dispatches successfully
    by reusing that worktree instead of failing on a second `git worktree add`."""
    from herdr_routines.gated_pr_flow import _dispatch_fix_worker

    branch = "auto/pipeline-20260904T050000Z"
    repo = _init_repo_with_branch(tmp_path, branch=branch)

    # Simulate the orchestrator's retained worktree: a second checkout of `branch`
    # living elsewhere, exactly as `git worktree add` would leave it.
    other_wt = tmp_path / "orchestrator-worktree"
    _git("worktree", "add", str(other_wt), branch, cwd=repo)

    job = make_fix_worker_job(tmp_path, repo=repo)
    patch_dispatch(monkeypatch, "ensure_repo", lambda job: job.repo)

    client = FakeFixWorkerClient(settle_status="idle")
    fix_pr = pr(
        81,
        head_ref=branch,
        author="bot",
        url="https://example.invalid/81",
        head_sha=None,
    )

    outcome = _dispatch_fix_worker(
        job=job,
        pr=fix_pr,
        reason="unresolved_threads",
        run_id="auto-fix-prs-20260904T053000Z",
        attempt=0,
        owner="acme",
        repo="widgets",
        client=client,  # type: ignore[arg-type]
        failing_checks="",
        thread_bodies="",
        starting=lambda _tree: None,
    )

    assert isinstance(outcome, _WorkerSettled)
    assert outcome.state == "done"
    # It must have run the agent in the orchestrator's existing worktree, not tried
    # (and failed) to create a second one at .worktrees/autofix-pr81.
    assert client.tab_create_cwd == str(other_wt)
    autofix_wt = repo / ".worktrees" / "autofix-pr81"
    assert not autofix_wt.exists()


def test_dispatch_failure_records_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Acceptance criterion 2 (issue 036): a dispatch failure's `reason` (and `error`)
    reach the terminal history record instead of being silently dropped (36b — the
    tick-level log used to print `done (...)` regardless of per-PR outcome, making any
    dispatch failure un-triageable from history.jsonl alone)."""
    from herdr_routines.auto_fix import EligiblePR

    history_path = tmp_path / "state" / "history.jsonl"
    monkeypatch.setenv("HERDR_PLUGIN_STATE_DIR", str(tmp_path / "state"))

    job = make_auto_fix_job(tmp_path)
    config = RoutinesConfig(jobs=(job,))
    client = FakeFullClient()

    patch_dispatch(monkeypatch, "RealGhClient", MockGhClient)
    patch_dispatch(monkeypatch, "subprocess", MockSubprocess())

    fix_pr = pr(
        81,
        head_ref="auto/pipeline-20260904T050000Z",
        author="bot",
        url="",
        head_sha="sha-before",
    )
    patch_dispatch(
        monkeypatch,
        "list_open_prs",
        lambda gh, *, owner, repo, branch_prefix, trusted_authors: [fix_pr],
    )
    patch_dispatch(
        monkeypatch,
        "is_eligible",
        lambda gh, *, owner, repo, pr, trusted_authors: EligiblePR(
            pr=pr, reason="unresolved_threads"
        ),
    )
    patch_dispatch(
        monkeypatch,
        "_dispatch_fix_worker",
        lambda **kwargs: _WorkerFailed(
            reason="worktree_creation_failed", error="boom: something specific"
        ),
    )

    t0 = datetime.now(UTC).replace(microsecond=0)
    run_tick(config, history_path, client=client, now=t0)  # type: ignore[arg-type] # registers
    t1 = t0 + timedelta(minutes=1)
    run_tick(config, history_path, client=client, now=t1)  # type: ignore[arg-type]

    records = read_job(history_path, job.name)
    dispatched = next(r for r in records if r.extra and r.extra.get("pr_number") == 81)
    assert dispatched.state == "failed"
    assert dispatched.extra is not None
    assert dispatched.extra["reason"] == "worktree_creation_failed"
    assert dispatched.extra["error"] == "boom: something specific"


_PR_RECORD_KEYS = [
    "pr_number",
    "headRefName",
    "attempt",
    "eligible_reason",
    "fix_worker_agent",
    "pane_id",
    "report_path",
    "report_written",
    "final_agent_status",
    "target",
]


@pytest.mark.parametrize(
    ("worker_result", "state", "extra_values", "trailing_keys"),
    [
        pytest.param(
            _WorkerFailed(reason="agent_start_failed", error="boom", pane_id="p1"),
            "failed",
            {
                "pane_id": "p1",
                "report_path": None,
                "report_written": False,
                "final_agent_status": None,
                "reason": "agent_start_failed",
                "error": "boom",
            },
            ["reason", "error"],
            id="failure-with-pane",
        ),
        pytest.param(
            _WorkerFailed(reason="clone_failed", error="nope"),
            "failed",
            {
                "pane_id": None,
                "report_path": None,
                "report_written": False,
                "final_agent_status": None,
                "reason": "clone_failed",
                "error": "nope",
            },
            ["reason", "error"],
            id="failure-without-pane",
        ),
        pytest.param(
            _WorkerSettled(
                state="done",
                pane_id="p2",
                report_path="/reports/r.md",
                report_bytes=12,
                final_agent_status="idle",
                session_id="sess-9",
            ),
            "done",
            {
                "pane_id": "p2",
                "report_path": "/reports/r.md",
                "report_written": True,
                "final_agent_status": "idle",
            },
            [],
            id="settled",
        ),
    ],
)
def test_dispatch_worker_result_history_record(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    worker_result: _WorkerResult,
    state: str,
    extra_values: dict[str, Any],
    trailing_keys: list[str],
) -> None:
    """The per-PR history record built from a fix-worker result: exact `extra` key order
    (it is the JSONL column order), the values copied from the worker, and the optional
    `reason`/`error` keys present only when the worker reported them."""
    from herdr_routines.auto_fix import EligiblePR

    history_path = tmp_path / "state" / "history.jsonl"
    monkeypatch.setenv("HERDR_PLUGIN_STATE_DIR", str(tmp_path / "state"))

    job = make_auto_fix_job(tmp_path)
    config = RoutinesConfig(jobs=(job,))
    client = FakeFullClient()

    patch_dispatch(monkeypatch, "RealGhClient", MockGhClient)
    patch_dispatch(monkeypatch, "subprocess", MockSubprocess())

    fix_pr = pr(
        81,
        head_ref="auto/pipeline-20260904T050000Z",
        author="bot",
        url="",
        head_sha="sha-before",
    )
    patch_dispatch(
        monkeypatch,
        "list_open_prs",
        lambda gh, *, owner, repo, branch_prefix, trusted_authors: [fix_pr],
    )
    patch_dispatch(
        monkeypatch,
        "is_eligible",
        lambda gh, *, owner, repo, pr, trusted_authors: EligiblePR(
            pr=pr, reason="unresolved_threads"
        ),
    )
    patch_dispatch(monkeypatch, "_dispatch_fix_worker", lambda **kwargs: worker_result)
    # The gates have their own tests; this one pins the record's shape for a settled worker.
    patch_dispatch(monkeypatch, "_verify_fix_worker", lambda *args, **kwargs: ())

    t0 = datetime.now(UTC).replace(microsecond=0)
    run_tick(config, history_path, client=client, now=t0)  # type: ignore[arg-type] # registers
    run_tick(config, history_path, client=client, now=t0 + timedelta(minutes=1))  # type: ignore[arg-type]

    [record] = [
        r
        for r in read_job(history_path, job.name)
        if r.extra and r.extra.get("pr_number") == 81
    ]
    assert record.state == state
    assert record.extra is not None
    assert list(record.extra) == _PR_RECORD_KEYS + trailing_keys
    assert record.extra["headRefName"] == "auto/pipeline-20260904T050000Z"
    assert record.extra["eligible_reason"] == "unresolved_threads"
    assert record.extra["target"] == "pr"
    for key, value in extra_values.items():
        assert record.extra[key] == value, key


def test_live_agent_guard_matches_dispatch_name(tmp_path: Path) -> None:
    """Acceptance criterion 4 (issue 036c): the double-dispatch guard must recognize a
    live fix-worker agent under the *actual* name the dispatcher creates
    (`build_worker_agent_name`, which always carries a run_id tail), not the bare
    `build_pr_agent_name` name that the dispatcher never creates."""
    from herdr_routines.auto_fix import build_pr_agent_name, build_worker_agent_name
    from herdr_routines.dispatch_common import _pr_worker_is_live

    job_name = "auto-fix-prs"
    pr_number = 81
    run_id = "auto-fix-prs-20260904T053000Z"
    real_name = build_worker_agent_name(job_name, pr_number, run_id)

    assert real_name != build_pr_agent_name(job_name, pr_number)

    client = FakeStatusClient({real_name: "working"})
    assert _pr_worker_is_live(client, job_name, pr_number) is True  # type: ignore[arg-type]

    idle_client = FakeStatusClient({real_name: "idle"})
    assert _pr_worker_is_live(idle_client, job_name, pr_number) is False  # type: ignore[arg-type]

    other_pr_client = FakeStatusClient(
        {build_worker_agent_name(job_name, 99, run_id): "working"}
    )
    assert _pr_worker_is_live(other_pr_client, job_name, pr_number) is False  # type: ignore[arg-type]


def test_tick_reconciles_launcher_failure_stub(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Issue 037: pipeline-launch.sh now writes a `## Outcome: failed` stub report itself
    when the orchestrator settles blocked/unknown, instead of leaving no report at all.
    A stub report reconciles exactly like the orchestrator's or the watchdog's own report
    would — on the very next tick, minutes after dispatch — rather than tick waiting out
    the full deadline+grace `no_report` bound (the 8h incident this issue documents)."""
    monkeypatch.setenv("HERDR_PLUGIN_STATE_DIR", str(tmp_path / "state"))
    history_path = tmp_path / "state" / "history.jsonl"
    job = make_pipeline_job(tmp_path)
    (job.repo / ".git").mkdir(parents=True, exist_ok=True)
    config = RoutinesConfig(jobs=(job,))
    client = FakePipelineClient()
    patch_dispatch(monkeypatch, "launch_pipeline", lambda argv, **kw: (0, "", ""))

    t0 = datetime.now(UTC).replace(microsecond=0)
    run_tick(config, history_path, client=client, now=t0)  # type: ignore[arg-type]
    t1 = t0 + timedelta(minutes=1)
    run_tick(config, history_path, client=client, now=t1)  # type: ignore[arg-type]
    running = next(r for r in read_job(history_path, job.name) if r.state == "running")
    bare_run_id = running.run_id.removeprefix(f"{job.name}-")  # type: ignore[union-attr]
    report_path = tmp_path / "state" / "reports" / f"pipeline-{bare_run_id}.md"
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(
        "# Pipeline run "
        f"{bare_run_id} — launcher stub report\n\n"
        "## Outcome: failed\n\n"
        "settle_status: blocked\n"
        f"tail: {report_path.parent}/{bare_run_id}.tail.txt\n"
    )

    # Only a couple of minutes after dispatch — nowhere near deadline_ms (25_200_000ms)
    # plus PIPELINE_RECONCILE_GRACE_MS. The report alone must be enough to reconcile.
    t2 = t1 + timedelta(minutes=1)
    outcome = run_tick(config, history_path, client=client, now=t2)  # type: ignore[arg-type]
    assert outcome.summaries == ("nightly-pipeline: failed (orchestrator_failed)",)
    assert outcome.any_job_failed is True
    records = read_job(history_path, job.name)
    assert [r.state for r in records[-1:]] == ["failed"]
    assert client.notifications  # a failure must notify


# ---------------------------------------------------------------------------
# Per-job retry (issue 008)
# ---------------------------------------------------------------------------


class FailOnceThenSucceedClient(FakeClient):
    """Fails with the given fail_at on the first call, then succeeds on subsequent
    attempts. Used to test the retry loop: execute_run is called multiple times
    within the same tick, so the client's call counter tracks which attempt we're on."""

    def __init__(self, *, fail_at: str, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._call_counts: dict[str, int] = {}
        self._fail_at = fail_at

    def _maybe_raise(self, call: str) -> None:
        self._call_counts[call] = self._call_counts.get(call, 0) + 1
        if call == self._fail_at and self._call_counts[call] == 1:
            raise HerdrCliError(f"{call} boom", exit_code=1)


class FailNTimesThenSucceedClient(FakeClient):
    """Fails with the given fail_at for the first N calls, then succeeds."""

    def __init__(self, *, fail_at: str, fail_count: int, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._call_counts: dict[str, int] = {}
        self._fail_at = fail_at
        self._fail_count = fail_count

    def _maybe_raise(self, call: str) -> None:
        self._call_counts[call] = self._call_counts.get(call, 0) + 1
        if call == self._fail_at and self._call_counts[call] <= self._fail_count:
            raise HerdrCliError(f"{call} boom", exit_code=1)


def test_default_no_retry_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Acceptance criterion 2: a job with no retry_* keys that fails invokes
    execute_run exactly once and appends exactly one terminal history record."""
    monkeypatch.setenv("HERDR_PLUGIN_STATE_DIR", str(tmp_path / "state"))
    history_path = tmp_path / "state" / "history.jsonl"
    job = make_job(tmp_path)
    config = RoutinesConfig(jobs=(job,))
    client = FakeClient(fail_at="agent_start")

    t0 = datetime.now(UTC).replace(microsecond=0)
    run_tick(config, history_path, client=client, now=t0)  # type: ignore[arg-type]  # registers
    t1 = t0 + timedelta(minutes=1)
    outcome = run_tick(config, history_path, client=client, now=t1)  # type: ignore[arg-type]

    assert outcome.summaries == ("a: failed (agent_start_failed)",)
    records = read_job(history_path, job.name)
    terminal = [r for r in records if r.state in ("done", "failed")]
    assert len(terminal) == 1
    assert terminal[0].state == "failed"
    assert terminal[0].extra is not None
    assert terminal[0].extra.get("attempt") == 0
    assert terminal[0].extra.get("max_retries") == 0


def test_retry_only_on_eligible_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Acceptance criterion 3: retry fires only when outcome.state == 'failed' and
    outcome.reason in retry_on and attempt < retry_attempts. Unlisted reasons never
    retry even with retry_attempts > 0. done/interrupted_unknown never retry."""
    monkeypatch.setenv("HERDR_PLUGIN_STATE_DIR", str(tmp_path / "state"))
    history_path = tmp_path / "state" / "history.jsonl"
    # retry_on only allows agent_start_failed, not agent_prompt_failed
    job = make_job(
        tmp_path,
        retry_attempts=2,
        retry_on=("agent_start_failed",),
    )
    config = RoutinesConfig(jobs=(job,))
    # Fail with agent_prompt_failed (not in retry_on) → no retry despite retry_attempts=2
    client = FakeClient(fail_at="agent_prompt_wait")

    t0 = datetime.now(UTC).replace(microsecond=0)
    run_tick(config, history_path, client=client, now=t0)  # type: ignore[arg-type]  # registers
    t1 = t0 + timedelta(minutes=1)
    outcome = run_tick(config, history_path, client=client, now=t1)  # type: ignore[arg-type]

    assert outcome.summaries == ("a: failed (agent_prompt_failed)",)
    records = read_job(history_path, job.name)
    terminal = [r for r in records if r.state in ("done", "failed")]
    # Only 1 terminal record: the initial failure, no retry
    assert len(terminal) == 1
    assert terminal[0].extra is not None
    assert terminal[0].extra["attempt"] == 0


def test_retry_bounded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """At most retry_attempts extra attempts are made, on later ticks, then the final
    failure is recorded and no further attempt occurs."""
    monkeypatch.setenv("HERDR_PLUGIN_STATE_DIR", str(tmp_path / "state"))
    history_path = tmp_path / "state" / "history.jsonl"
    # retry_attempts=2 means 2 extra attempts after the first failure = 3 total
    job = make_job(
        tmp_path,
        cron="0 5 * * *",
        retry_attempts=2,
        retry_on=("agent_start_failed",),
    )
    config = RoutinesConfig(jobs=(job,))
    client = FailNTimesThenSucceedClient(
        fail_at="agent_start", fail_count=10, settle_status="idle"
    )

    t0 = datetime(2026, 1, 1, 4, 59, tzinfo=UTC)
    run_tick(config, history_path, client=client, now=t0)  # type: ignore[arg-type]  # registers
    t1 = t0 + timedelta(minutes=1)
    run_tick(config, history_path, client=client, now=t1)  # type: ignore[arg-type]
    run_tick(config, history_path, client=client, now=t1 + timedelta(minutes=5))  # type: ignore[arg-type]
    run_tick(config, history_path, client=client, now=t1 + timedelta(minutes=15))  # type: ignore[arg-type]

    records = read_job(history_path, job.name)
    terminal = [r for r in records if r.state == "failed"]
    running = [r for r in records if r.state == "running"]
    from herdr_routines.retry import pending_retry

    assert len(terminal) == 3  # attempt 0, 1, 2 all failed
    assert len(running) == 3  # initial + retry1 + retry2
    assert pending_retry(records) is None
    last_terminal = terminal[-1]
    assert last_terminal.extra is not None
    assert last_terminal.extra["attempt"] == 2
    assert last_terminal.extra["final_attempt"] is True


def test_retry_history_distinct(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each attempt is logged distinctly with attempt index, a fresh run_id linked by
    retried_from_run_id, and last_terminal_run returns the final attempt."""
    monkeypatch.setenv("HERDR_PLUGIN_STATE_DIR", str(tmp_path / "state"))
    history_path = tmp_path / "state" / "history.jsonl"
    job = make_job(
        tmp_path,
        cron="0 5 * * *",
        retry_attempts=1,
        retry_on=("agent_start_failed",),
    )
    config = RoutinesConfig(jobs=(job,))
    client = FailOnceThenSucceedClient(fail_at="agent_start", settle_status="idle")

    t0 = datetime(2026, 1, 1, 4, 59, tzinfo=UTC)
    run_tick(config, history_path, client=client, now=t0)  # type: ignore[arg-type]  # registers
    t1 = t0 + timedelta(minutes=1)
    run_tick(config, history_path, client=client, now=t1)  # type: ignore[arg-type]
    run_tick(config, history_path, client=client, now=t1 + timedelta(minutes=5))  # type: ignore[arg-type]

    records = read_job(history_path, job.name)
    run_records = [r for r in records if r.run_id is not None]
    assert [r.state for r in run_records] == ["running", "failed", "running", "done"]
    running0, failed0, running1, done1 = run_records

    assert running0.run_id is not None
    assert failed0.run_id == running0.run_id
    assert running1.run_id != running0.run_id
    assert done1.run_id == running1.run_id
    assert running1.extra is not None
    assert running1.extra["retried_from_run_id"] == running0.run_id

    assert failed0.extra is not None
    assert failed0.extra["attempt"] == 0
    assert failed0.extra["reason"] == "agent_start_failed"
    assert done1.extra is not None
    assert done1.extra["attempt"] == 1
    assert done1.extra["final_attempt"] is True

    # last_terminal_run returns the final attempt's record (the done)
    from herdr_routines.history import last_terminal_run

    last = last_terminal_run(history_path, job.name)
    assert last is not None
    assert last.state == "done"
    assert last.run_id == running1.run_id


# ---------------------------------------------------------------------------
# Issue 007: Approval path for blocked runs
# ---------------------------------------------------------------------------


def test_blocked_emits_single_actionable_notification(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC 1: A blocked settle emits exactly one actionable notification whose body
    identifies the job, run_id, pane_id and agent, and includes a permission prompt
    excerpt (truncated, best-effort) plus an approval hint; title is
    ``herdr-routines: <job> blocked`` and sound is ``request``."""
    monkeypatch.setenv("HERDR_PLUGIN_STATE_DIR", str(tmp_path / "state"))
    history_path = tmp_path / "state" / "history.jsonl"
    job = make_job(tmp_path)
    config = RoutinesConfig(jobs=(job,))
    client = FakeClient(settle_status="blocked")

    t0 = datetime.now(UTC).replace(microsecond=0)
    run_tick(config, history_path, client=client, now=t0)  # type: ignore[arg-type] # registers
    t1 = t0 + timedelta(minutes=1)
    outcome = run_tick(config, history_path, client=client, now=t1)  # type: ignore[arg-type]

    assert outcome.any_job_failed is True
    assert len(client.notifications) == 1
    title, body, sound = client.notifications[0]
    assert title == "herdr-routines: a blocked"
    assert sound == "request"
    assert body is not None
    assert "job=a" in body
    assert "run=" in body
    assert "pane=" in body
    assert "agent=" in body
    assert "Reply to this message to approve" in body


def test_blocked_notification_gated_as_failure_across_all_policies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC 2: The blocked notification is gated as ``failure`` so it fires under every
    ``notify_policy`` (always, terminal, on-finding, on-failure) and is never suppressed."""
    monkeypatch.setenv("HERDR_PLUGIN_STATE_DIR", str(tmp_path / "state"))
    for policy in ("always", "terminal", "on-finding", "on-failure"):
        history_path = tmp_path / "state" / f"history-{policy}.jsonl"
        job = make_job(tmp_path, notify_policy=policy)
        config = RoutinesConfig(jobs=(job,))
        client = FakeClient(settle_status="blocked")

        t0 = datetime.now(UTC).replace(microsecond=0)
        run_tick(config, history_path, client=client, now=t0)  # type: ignore[arg-type]
        t1 = t0 + timedelta(minutes=1)
        run_tick(config, history_path, client=client, now=t1)  # type: ignore[arg-type]

        assert len(client.notifications) >= 1, (
            f"blocked must notify under notify_policy={policy}"
        )
        last_title = client.notifications[-1][0]
        assert last_title == "herdr-routines: a blocked", (
            f"wrong title under notify_policy={policy}"
        )
        client.notifications.clear()


def test_blocked_does_not_renotify_on_next_tick(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC 3: A blocked run_id is notified exactly once — a subsequent tick does not
    re-notify for the same terminal failed/blocked record (last_terminal_run advances
    past it)."""
    monkeypatch.setenv("HERDR_PLUGIN_STATE_DIR", str(tmp_path / "state"))
    history_path = tmp_path / "state" / "history.jsonl"
    job = make_job(tmp_path)
    config = RoutinesConfig(jobs=(job,))
    client = FakeClient(settle_status="blocked")

    t0 = datetime.now(UTC).replace(microsecond=0)
    run_tick(config, history_path, client=client, now=t0)  # type: ignore[arg-type] # registers
    t1 = t0 + timedelta(minutes=1)
    run_tick(config, history_path, client=client, now=t1)  # type: ignore[arg-type] # blocked

    blocked_notifications = [
        n for n in client.notifications if n[0] == "herdr-routines: a blocked"
    ]
    assert len(blocked_notifications) == 1
    first_body = blocked_notifications[0][1]
    assert first_body is not None

    # Extract the run_id from the notification body to verify exact-once.
    first_run_id = next(
        line.split("=", 1)[1]
        for line in first_body.splitlines()
        if line.startswith("run=")
    )

    # A subsequent tick may start a *new* run (new cron occurrence) that also gets
    # blocked — that's a fresh notification for a different run_id. The spec contract
    # is that the *same* run_id is never re-notified.
    t2 = t1 + timedelta(minutes=1)
    run_tick(config, history_path, client=client, now=t2)  # type: ignore[arg-type]

    all_blocked_bodies = [
        n[1] for n in client.notifications if n[0] == "herdr-routines: a blocked"
    ]
    same_run_count = sum(
        1
        for body in all_blocked_bodies
        if body is not None and f"run={first_run_id}" in body
    )
    assert same_run_count == 1, (
        f"run_id {first_run_id!r} was notified {same_run_count} times (expected exactly 1)"
    )


# ---------------------------------------------------------------------------
# Issue 011: pane/session retention — pipeline workers capture tail before close
# ---------------------------------------------------------------------------


class TailTrackingFixClient:
    """Records whether agent_read_visible was called before pane_close in
    _dispatch_fix_worker, and writes visible screen content to the tail file."""

    def __init__(self, *, visible_screen: str = "") -> None:
        self.visible_screen = visible_screen
        self.calls: list[str] = []
        self.closed_panes: list[str] = []
        self.read_visible_before_close: bool | None = None

    def tab_create(self, *, cwd, label=None):
        self.calls.append("tab_create")
        return "w1:p1"

    def agent_start(
        self, *, name, kind, pane_id, start_timeout_ms, model=None, session_id=None
    ):
        self.calls.append("agent_start")

    def agent_interactive_ready(self, target):
        return True

    def agent_prompt_wait_with_watchdog(
        self, *, target, text, timeout_ms, poll_interval_s=30.0, on_poll=None
    ):
        self.calls.append("agent_prompt_wait_with_watchdog")
        return "idle"

    def agent_read_visible(self, target, *, lines=200):
        self.calls.append("agent_read_visible")
        return self.visible_screen

    def pane_close(self, pane_id):
        self.calls.append("pane_close")
        self.closed_panes.append(pane_id)
        self.read_visible_before_close = "agent_read_visible" in self.calls

    def agent_session_id(self, target):
        self.calls.append("agent_session_id")
        return "ses_pipeline123"

    def agent_statuses(self) -> dict[str, str]:
        return {}


def test_pipeline_workers_capture_tail_before_close(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC 6: Pipeline gated/base workers mirror the same capture-before-close with
    agent_read_visible --lines 200 and single tail file."""
    from herdr_routines.gated_pr_flow import _dispatch_fix_worker

    branch = "auto/pipeline-20260913T050000Z"
    repo = _init_repo_with_branch(tmp_path, branch=branch)

    job = make_fix_worker_job(tmp_path, repo=repo)
    patch_dispatch(monkeypatch, "ensure_repo", lambda job: job.repo)

    client = TailTrackingFixClient(visible_screen="pipeline worker tail output")
    fix_pr = pr(
        99,
        head_ref=branch,
        author="bot",
        url="https://example.invalid/99",
        head_sha=None,
    )

    outcome = _dispatch_fix_worker(
        job=job,
        pr=fix_pr,
        reason="failing_checks",
        run_id="auto-fix-prs-20260913T050000Z",
        attempt=0,
        owner="acme",
        repo="widgets",
        client=client,  # type: ignore[arg-type]
        failing_checks="",
        thread_bodies="",
        starting=lambda _tree: None,
    )

    assert isinstance(outcome, _WorkerSettled)
    assert outcome.state == "done"
    assert client.read_visible_before_close is True
    # Visible source used, not recent-unwrapped.
    assert "agent_read_visible" in client.calls
    assert "pane_close" in client.calls


# ---------------------------------------------------------------------------
# Issue 021: history rotation in the tick preamble
# ---------------------------------------------------------------------------


def test_run_tick_rotates_and_survives_rotation_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Acceptance 7: the tick rotates, and rotation is as best-effort as the `/tmp` reap above
    it — an exception is logged and the jobs still run, because a state-dir housekeeping
    failure must not be the reason systemd marks the unit failed and an operator's job never
    dispatched.

    Rotation is invisible to readers: the records move to a roll, and `read_job` still sees
    them in order, so a rotation cannot make a job look unregistered.
    """
    monkeypatch.setenv("HERDR_PLUGIN_STATE_DIR", str(tmp_path / "state"))
    history_path = tmp_path / "state" / "history.jsonl"
    job = make_job(tmp_path, cron="0 3 * * *")
    t0 = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)

    # 1 byte of headroom, so the first tick's `registered` record trips it.
    config = RoutinesConfig(jobs=(job,), retention=Retention(history_max_bytes=1))
    with caplog.at_level("INFO"):
        outcome = run_tick(config, history_path, client=FakeClient(), now=t0)  # type: ignore[arg-type]

    assert outcome.summaries == ("a: registered",), "rotation must not change dispatch"
    rolls = rolled_history_paths(history_path)
    assert len(rolls) == 1
    assert rolls[0] == rolled_path(history_path, t0)
    assert (
        HistoryRecord(ts=t0, job="a", state="registered")
        == read_job(history_path, "a")[0]
    )
    assert history_path.read_text() == "", "the live log starts empty and appendable"

    # The next tick's own record trips the threshold again, and the reader is unaffected:
    # both rolls are read in order, the job is still the one registered on day one (not a
    # fresh arrival, which is what a lost or reset log would look like), and nothing is
    # duplicated.
    t1 = t0 + timedelta(days=1)
    outcome = run_tick(config, history_path, client=FakeClient(), now=t1)  # type: ignore[arg-type]
    assert outcome.summaries == ("a: missed",)
    assert [r.state for r in read_job(history_path, "a")] == ["registered", "missed"]
    assert len(rolled_history_paths(history_path)) == 2
    assert history_path.read_text() == "", "each tick rolls what it just wrote"

    # 2: a rotation that raises is logged, and the tick carries on.
    def exploding_rotate(*args: Any, **kwargs: Any) -> None:
        raise OSError("no space left on device")

    monkeypatch.setattr("herdr_routines.tick.maybe_rotate", exploding_rotate)
    caplog.clear()
    with caplog.at_level("WARNING"):
        later = t1 + timedelta(days=1)
        outcome = run_tick(config, history_path, client=FakeClient(), now=later)  # type: ignore[arg-type]

    assert "history rotation failed (continuing)" in caplog.text
    assert outcome.summaries == ("a: missed",), "dispatch is unaffected by the rotation"
    assert outcome.any_job_failed is False
    # And the record the failed rotation was supposed to sweep is still there — a rotation
    # error loses nothing.
    assert [r.state for r in read_job(history_path, "a")][-1] == "missed"


# -- issue 054 phase A: an empty backlog is a quiet skip, not a failure ------------------


def test_pipeline_skipped_report_classifies_as_skipped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Issue 052 via phase A: `pipeline-prepare` writes
    `## Outcome: skipped (no_feature)` and no agent ever starts, so the run that tick
    reconciles is a *skip*. It gets its own terminal history state — not `failed`
    (nothing broke) and not `done` (nothing was built), which matters because `done`
    feeds the success notification and the pipeline's green/red history."""
    monkeypatch.setenv("HERDR_PLUGIN_STATE_DIR", str(tmp_path / "state"))
    history_path = tmp_path / "state" / "history.jsonl"
    job = make_pipeline_job(tmp_path)
    (job.repo / ".git").mkdir(parents=True, exist_ok=True)
    config = RoutinesConfig(jobs=(job,))
    client = FakePipelineClient()
    patch_dispatch(monkeypatch, "launch_pipeline", lambda argv, **kw: (0, "", ""))

    t0 = datetime.now(UTC).replace(microsecond=0)
    run_tick(config, history_path, client=client, now=t0)  # type: ignore[arg-type]
    t1 = t0 + timedelta(minutes=1)
    run_tick(config, history_path, client=client, now=t1)  # type: ignore[arg-type]
    running = next(r for r in read_job(history_path, job.name) if r.state == "running")
    bare_run_id = running.run_id.removeprefix(f"{job.name}-")  # type: ignore[union-attr]
    report_path = tmp_path / "state" / "reports" / f"pipeline-{bare_run_id}.md"
    report_path.parent.mkdir(parents=True, exist_ok=True)
    # Exactly what pipeline_state.write_report emits.
    report_path.write_text(
        f"# pipeline run {running.run_id}\n\n"
        "## Outcome: skipped (no_feature)\n"
        "reason: no open unclaimed issue in docs/process/issues\n"
    )

    t2 = t0 + timedelta(minutes=2)
    outcome = run_tick(config, history_path, client=client, now=t2)  # type: ignore[arg-type]

    assert outcome.summaries == ("nightly-pipeline: skipped",)
    # A skip is not a break, so tick's failure signal stays clear.
    assert outcome.any_job_failed is False
    record = read_job(history_path, job.name)[-1]
    assert record.state == "skipped"
    # The reason is recorded, so `tick` history answers "why was nothing built?".
    assert (record.extra or {}).get("reason") == "no_feature"
    # And the run is closed, not left in flight for the next tick to re-reconcile.
    assert record.run_id == running.run_id


def test_pipeline_skipped_report_sends_no_failure_notification(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The user-visible half of the skip. The reconcile path returns on `skipped`
    before the failure notify, so an empty backlog at 05:00 does not page anyone.
    Compare the `failed` case in the same shape: it does notify, which is what makes
    this assertion mean something."""
    monkeypatch.setenv("HERDR_PLUGIN_STATE_DIR", str(tmp_path / "state"))
    history_path = tmp_path / "state" / "history.jsonl"
    job = make_pipeline_job(tmp_path)
    (job.repo / ".git").mkdir(parents=True, exist_ok=True)
    config = RoutinesConfig(jobs=(job,))
    client = FakePipelineClient()
    patch_dispatch(monkeypatch, "launch_pipeline", lambda argv, **kw: (0, "", ""))

    t0 = datetime.now(UTC).replace(microsecond=0)
    run_tick(config, history_path, client=client, now=t0)  # type: ignore[arg-type]
    t1 = t0 + timedelta(minutes=1)
    run_tick(config, history_path, client=client, now=t1)  # type: ignore[arg-type]
    running = next(r for r in read_job(history_path, job.name) if r.state == "running")
    bare_run_id = running.run_id.removeprefix(f"{job.name}-")  # type: ignore[union-attr]
    report_path = tmp_path / "state" / "reports" / f"pipeline-{bare_run_id}.md"
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text("## Outcome: skipped (no_feature)\nreason: none\n")

    run_tick(config, history_path, client=client, now=t0 + timedelta(minutes=2))  # type: ignore[arg-type]

    assert client.notifications == [], (
        f"a no-feature skip must not notify: {client.notifications}"
    )


@pytest.mark.parametrize(
    ("marker", "expected_reason"),
    [
        ("skipped (no_feature)", "no_feature"),
        # The audit-trail pin: a skip that is *not* an empty backlog must say so. The
        # hardcoded `reason = "no_feature"` this replaces filed every skip under one
        # label, so a `deadline_not_reached` night read as a healthy no-op.
        ("skipped (deadline_not_reached)", "deadline_not_reached"),
        ("skipped (worktree_reused)", "worktree_reused"),
        # A bare `skipped` with no reason of its own gets no reason invented for it.
        ("skipped", None),
    ],
)
def test_pipeline_skip_reason_comes_from_the_marker_not_a_constant(
    marker: str, expected_reason: str | None
) -> None:
    """`_classify_pipeline_outcome` parses the parenthesised reason out of the marker
    exactly as it already does for `failed (watchdog)` / `failed (quota_exhausted)`, so
    the history line a human reads at 08:00 cannot claim a cause the report never
    stated. A missing reason stays missing."""
    state, reason = _classify_pipeline_outcome(f"## Outcome: {marker}\n")
    assert state == "skipped"
    assert reason == expected_reason


def test_pipeline_skip_reason_does_not_reopen_a_retry() -> None:
    """Returning a reason for a skip must not make a skip retryable: the retry path is
    gated on `reason == "quota_exhausted"` *and* state `failed`, and the reconcile path
    returns on `skipped` first. This pins that the new reason is inert for retries."""
    state, reason = _classify_pipeline_outcome(
        "## Outcome: skipped (quota_exhausted)\n"
    )
    assert (state, reason) == ("skipped", "quota_exhausted")
    # A failed outcome with the same text still takes the retry branch's reason.
    assert _classify_pipeline_outcome("## Outcome: failed (quota_exhausted)\n") == (
        "failed",
        "quota_exhausted",
    )


def test_tick_classifies_resume_failed() -> None:
    """Issue 068: a resume attempt whose launcher unit failed to register gets its own
    history reason, so the morning line says what actually happened — not
    `orchestrator_failed`, and not `watchdog_killed` (no worker was killed on this
    path)."""
    state, reason = _classify_pipeline_outcome("## Outcome: failed (resume_failed)\n")
    assert (state, reason) == ("failed", "resume_failed")


# -- reaping a dead run's agents that herdr restored after a reboot (2026-10-01) ---------


class FakeReapClient:
    def __init__(self, agents: dict[str, tuple[str, str]]) -> None:
        self.agents = agents
        self.closed: list[str] = []

    def agent_panes_by_status(self) -> dict[str, tuple[str, str]]:
        return self.agents

    def pane_close(self, pane_id: str) -> None:
        self.closed.append(pane_id)


BOOT = datetime(2026, 10, 1, 7, 8, 11, tzinfo=UTC)
RESTORED = {
    "rt-babysit-prs": ("blocked", "w1:p1"),
    "rt-babysit-prs-pr141-7bab327ef94": ("blocked", "w2G:pF"),
    "rt-babysit-prs-gate-0a1b2c3d": ("blocked", "w3:p1"),
    "rt-babysit-prs-nightly": ("blocked", "w4:p1"),  # a different job
    "pl-1-20261001t050000z": ("blocked", "w6E:p1"),  # the watchdog's, not tick's
}


def _stale(ts: datetime) -> HistoryRecord:
    return HistoryRecord(
        ts=ts, job="babysit-prs", state="running", run_id="babysit-prs-20261001T070000Z"
    )


def test_is_job_agent_matches_own_and_worker_names_only(tmp_path: Path) -> None:
    job = make_job(tmp_path, name="babysit-prs", workspace="worktree")
    assert _is_job_agent("rt-babysit-prs", job)
    assert _is_job_agent("rt-babysit-prs-pr141-7bab327ef94", job)
    assert _is_job_agent("rt-babysit-prs-pr7", job)
    assert _is_job_agent("rt-babysit-prs-gate-0a1b2c3d", job)
    assert not _is_job_agent("rt-babysit-prs-nightly", job)
    assert not _is_job_agent("rt-babysit", job)
    assert not _is_job_agent("pl-1-20261001t050000z", job)
    # A job named `foo-gab` is not job `foo`'s gate worker in its short `-g<hash>` form,
    # which is only ever as long as the cap.
    foo = make_job(tmp_path, name="foo", workspace="worktree")
    assert not _is_job_agent("rt-foo-gab", foo)


def test_reap_closes_a_pre_boot_runs_agents(tmp_path: Path) -> None:
    job = make_job(tmp_path, name="babysit-prs", workspace="worktree")
    client = FakeReapClient(RESTORED)

    reaped = _reap_agents_of_rebooted_run(
        client,  # type: ignore[arg-type]
        job,
        _stale(BOOT - timedelta(minutes=7)),
        boot_epoch=BOOT.timestamp(),
    )

    assert reaped == [
        "rt-babysit-prs",
        "rt-babysit-prs-gate-0a1b2c3d",
        "rt-babysit-prs-pr141-7bab327ef94",
    ]
    assert sorted(client.closed) == ["w1:p1", "w2G:pF", "w3:p1"]


@pytest.mark.parametrize(
    ("workspace", "started", "boot_epoch"),
    [
        # Started after the boot: the host did not reboot under it — a blocked agent
        # may be a human's to inspect.
        ("worktree", BOOT + timedelta(minutes=5), BOOT.timestamp()),
        # Boot time unreadable: can't tell, so don't touch anything.
        ("worktree", BOOT - timedelta(minutes=7), None),
        # Root mode: the pane is the ambient workspace.
        ("root", BOOT - timedelta(minutes=7), BOOT.timestamp()),
    ],
)
def test_reap_leaves_agents_alone_unless_the_host_rebooted_under_the_run(
    tmp_path: Path, workspace: str, started: datetime, boot_epoch: float | None
) -> None:
    job = make_job(tmp_path, name="babysit-prs", workspace=workspace)
    client = FakeReapClient(RESTORED)

    reaped = _reap_agents_of_rebooted_run(
        client,  # type: ignore[arg-type]
        job,
        _stale(started),
        boot_epoch=boot_epoch,
    )

    assert reaped == []
    assert client.closed == []


# -- run_tick per-job catch-all ---------------------------------------------------------


def _raising_process_job(*, open_running_for: set[str], raising: set[str]) -> Any:
    """A `_process_job` stand-in: jobs in `open_running_for` leave a `running` record
    behind, jobs in `raising` then raise, everything else succeeds."""

    def fake(
        job: Job,
        history_path: Path,
        *,
        client: Any,
        now: datetime,
        trusted_review_authors: tuple[str, ...] = (),
    ) -> tuple[str, bool]:
        if job.name in open_running_for:
            append(
                history_path,
                HistoryRecord(ts=now, job=job.name, state="running", run_id="run-1"),
            )
        if job.name in raising:
            raise ValueError("boom")
        return f"{job.name}: done", False

    return fake


def test_run_tick_continues_after_job_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One job raising unexpectedly must not skip the rest. The tick holds no job lock, so
    a run that is open may be another process's: it stays open, and the failure gets a row
    of its own (issue 113)."""
    history_path = tmp_path / "state" / "history.jsonl"
    config = RoutinesConfig(
        jobs=(make_job(tmp_path, name="a"), make_job(tmp_path, name="b"))
    )
    monkeypatch.setattr(
        "herdr_routines.tick._process_job",
        _raising_process_job(open_running_for={"a"}, raising={"a"}),
    )
    now = datetime.now(UTC)

    outcome = run_tick(config, history_path, client=FakeStatusClient(), now=now)  # type: ignore[arg-type]

    assert outcome.summaries == ("a: failed (unexpected_error)", "b: done")
    assert outcome.any_job_failed is True
    records = read_job(history_path, "a")
    assert [(r.state, r.run_id) for r in records] == [
        ("running", "run-1"),
        ("failed", None),
    ]
    assert open_run(records) == records[0]
    assert records[-1].extra is not None
    assert records[-1].extra["reason"] == "unexpected_error"


def test_run_tick_job_raising_before_running_record_gets_failed_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    history_path = tmp_path / "state" / "history.jsonl"
    config = RoutinesConfig(
        jobs=(make_job(tmp_path, name="a"), make_job(tmp_path, name="b"))
    )
    monkeypatch.setattr(
        "herdr_routines.tick._process_job",
        _raising_process_job(open_running_for=set(), raising={"a"}),
    )

    outcome = run_tick(
        config,
        history_path,
        client=FakeStatusClient(),  # type: ignore[arg-type]
        now=datetime.now(UTC),
    )

    assert outcome.summaries[-1] == "b: done"
    records = read_job(history_path, "a")
    assert [(r.state, r.run_id) for r in records] == [("failed", None)]


def test_run_tick_pipeline_job_raising_leaves_running_record_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pipeline job's detached unit may still be live and the watchdog owns finalising
    its `running` record, so the catch-all must not close it."""
    history_path = tmp_path / "state" / "history.jsonl"
    config = RoutinesConfig(
        jobs=(
            make_job(tmp_path, name="p", kind="pipeline"),
            make_job(tmp_path, name="b"),
        )
    )
    monkeypatch.setattr(
        "herdr_routines.tick._process_job",
        _raising_process_job(open_running_for={"p"}, raising={"p"}),
    )

    outcome = run_tick(
        config,
        history_path,
        client=FakeStatusClient(),  # type: ignore[arg-type]
        now=datetime.now(UTC),
    )

    assert outcome.summaries[-1] == "b: done"
    assert outcome.any_job_failed is True
    records = read_job(history_path, "p")
    assert [(r.state, r.run_id) for r in records] == [
        ("running", "run-1"),
        ("failed", None),
    ]
    assert open_run(records) == records[0]


def test_pipeline_open_run_without_run_id_raises_a_clear_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A hand-edited or corrupt `running` line with no run_id cannot be reconciled; it
    must fail with a message (run_tick's catch-all records it), not an AssertionError that
    `python -O` would skip."""
    history_path = tmp_path / "state" / "history.jsonl"
    job = make_pipeline_job(tmp_path)
    t0 = datetime.now(UTC).replace(microsecond=0)
    append(history_path, HistoryRecord(ts=t0, job=job.name, state="registered"))
    append(history_path, HistoryRecord(ts=t0, job=job.name, state="running"))
    patch_dispatch(monkeypatch, "_pipeline_run_is_live", lambda *a, **kw: False)

    with pytest.raises(RuntimeError, match="open pipeline run record has no run_id"):
        _process_pipeline_job(
            job,
            history_path,
            client=FakeStatusClient(),  # type: ignore[arg-type]
            now=t0 + timedelta(minutes=1),
        )


# -- base-target gate budget (limits fix-agent dispatches, not gate runs) ---------------


class FakeBaseGateClient:
    """Records fix-agent dispatches; any pane/agent call means a fix agent was started."""

    def __init__(self) -> None:
        self.dispatched: list[str] = []

    def tab_create(self, *, cwd, label=None):
        self.dispatched.append("tab_create")
        raise AssertionError("fix agent must not be dispatched")

    def notification_show(self, title, *, body=None, sound="none"):
        pass


def _base_gate_job(tmp_path: Path) -> Job:
    from herdr_routines.config import GateCheck

    return make_job(
        tmp_path,
        target="base",
        checks=(GateCheck(kind="command", command="true"),),
        max_attempts_per_target=3,
    )


def _exhaust_base_budget(history_path: Path, job_name: str) -> None:
    for i in range(3):
        append(
            history_path,
            HistoryRecord(
                ts=datetime(2026, 8, 30, 6, i, tzinfo=UTC),
                job=job_name,
                state="done",
                run_id=f"{job_name}-{i}",
                extra={
                    "gate": "failed",
                    "target": "base",
                    "gate_branch": f"auto/{job_name}-{i}",
                },
            ),
        )


def _run_base_gate(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    history_path: Path,
    *,
    checks_pass: bool,
) -> tuple[str, bool]:
    from herdr_routines.auto_fix import GateOutcome
    from herdr_routines.gated_base_flow import _process_base_target

    monkeypatch.setattr(
        "subprocess.run",
        lambda *a, **k: subprocess.CompletedProcess(a, 0, "", ""),
    )
    patch_dispatch(
        monkeypatch,
        "run_checks",
        lambda checks, *, cwd, **kw: GateOutcome(
            passed=checks_pass,
            results=(),
            combined_output="" if checks_pass else "boom",
        ),
    )
    return _process_base_target(
        _base_gate_job(tmp_path),
        history_path,
        client=FakeBaseGateClient(),  # type: ignore[arg-type]
        now=datetime(2026, 8, 30, 7, 0, tzinfo=UTC),
        occurrence=tick_module.Occurrence("a-20260830T070000Z", {"trigger": "cron"}),
    )


def test_base_gate_exhausted_budget_still_records_a_passing_run(
    tmp_path: Path, tmp_history_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from herdr_routines.auto_fix import consecutive_base_gate_failures

    _exhaust_base_budget(tmp_history_path, "a")
    assert consecutive_base_gate_failures(tmp_history_path, "a") == 3

    summary, failed = _run_base_gate(
        monkeypatch, tmp_path, tmp_history_path, checks_pass=True
    )

    assert (summary, failed) == ("a: done (gate passed)", False)
    last = read_job(tmp_history_path, "a")[-1]
    assert last.state == "done"
    assert last.extra is not None and last.extra["gate"] == "passed"
    assert consecutive_base_gate_failures(tmp_history_path, "a") == 0


def test_base_gate_exhausted_budget_skips_fix_agent_when_checks_fail(
    tmp_path: Path, tmp_history_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from herdr_routines.auto_fix import consecutive_base_gate_failures

    _exhaust_base_budget(tmp_history_path, "a")

    summary, failed = _run_base_gate(
        monkeypatch, tmp_path, tmp_history_path, checks_pass=False
    )

    # FakeBaseGateClient.tab_create raises if a fix agent is dispatched.
    assert (summary, failed) == ("a: skipped (max_attempts_exceeded)", False)
    last = read_job(tmp_history_path, "a")[-1]
    assert last.state == "skipped"
    assert last.extra is not None
    assert last.extra["reason"] == "max_attempts_exceeded"
    assert consecutive_base_gate_failures(tmp_history_path, "a") == 3


# -- issue 105: base-target failure exits, quota walls and blocked fix workers ----------


class _BaseWorkerClient:
    """A base-target fix worker that fails at `fail_at`, or ends as `ending`: `idle`,
    `blocked`, `quota` (the watchdog kills it on opencode's quota screen), or
    `quota_settled` / `quota_blocked` (it settles with that screen showing)."""

    def __init__(self, *, fail_at: str | None = None, ending: str = "idle") -> None:
        self.fail_at = fail_at
        self.ending = ending
        # Each prompt ends as the next of these, then as `ending`.
        self.endings: list[str] = []
        self.on_prompt: Callable[[str], object] | None = None
        self.cwd: str | None = None
        self.models: list[str | None] = []
        self.started: list[str] = []
        self.notifications: list[tuple[str, str | None, str]] = []

    def tab_create(self, *, cwd, label=None):
        self.cwd = cwd
        return "w1:p1"

    def agent_start(
        self, *, name, kind, pane_id, start_timeout_ms, model=None, session_id=None
    ):
        if self.fail_at == "start":
            raise HerdrCliError("agent start failed", exit_code=1)
        self.started.append(name)
        self.models.append(model)

    def agent_interactive_ready(self, target):
        return self.fail_at != "ready"

    def agent_prompt_wait_with_watchdog(
        self, *, target, text, timeout_ms, poll_interval_s=30.0, on_poll=None
    ):
        if self.endings:
            self.ending = self.endings.pop(0)
        if self.on_prompt is not None:
            assert self.cwd is not None
            self.on_prompt(self.cwd)
        if self.fail_at == "prompt":
            raise HerdrCliError("prompt rejected", exit_code=1)
        if self.ending == "quota":
            raise PromptWatchdogKilled(
                "failure marker matched",
                marker="Free usage exceeded",
                screen_text="Error: Free usage exceeded",
            )
        if self.ending.startswith("quota_"):
            return "blocked" if self.ending == "quota_blocked" else "idle"
        return self.ending

    def agent_read_visible(self, target, *, lines=200):
        screens = {
            "quota_settled": "quota_shaped_settled_error",
            "quota_blocked": "quota_zen_free_limit_modal_blocked",
        }
        if self.ending not in screens:
            return ""
        fixtures = Path(__file__).parent / "fixtures" / "opencode2_screens"
        return (fixtures / f"{screens[self.ending]}.txt").read_text()

    def agent_session_id(self, target):
        return "ses-base"

    def pane_close(self, pane_id):
        pass

    def agent_statuses(self) -> dict[str, str]:
        return {}

    def notification_show(self, title, *, body=None, sound="none"):
        self.notifications.append((title, body, sound))


class _BaseGateWorld:
    """A gated base job over a real repo, ticked at whole minutes after `T0`."""

    T0 = datetime(2026, 12, 1, 5, 0, tzinfo=UTC)

    def __init__(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        client: _BaseWorkerClient,
        *,
        check: str = "false",
        **job_overrides: Any,
    ) -> None:
        monkeypatch.setenv("HERDR_PLUGIN_STATE_DIR", str(tmp_path / "state"))
        monkeypatch.setattr("herdr_routines.agent_run.PROMPT_RETRY_DELAYS_S", ())
        monkeypatch.setattr("herdr_routines.agent_run.READY_POLL_INTERVAL_S", 0.0)
        self.history_path = tmp_path / "state" / "history.jsonl"
        self.repo = _init_repo_with_branch(tmp_path, branch="feature")
        self.client = client
        job = make_job(
            tmp_path,
            kind="gated",
            target="base",
            checks=(GateCheck(kind="command", command=check),),
            repo=self.repo,
            workspace="worktree",
            notify_policy="on-failure",
            start_timeout_ms=1,
        )
        self.job = replace(job, **job_overrides)
        self.config = RoutinesConfig(jobs=(self.job,))
        run_tick(self.config, self.history_path, client=client, now=self.T0)  # type: ignore[arg-type] # registers

    def run_id(self, minute: int) -> str:
        return make_run_id(self.job.name, self.T0 + timedelta(minutes=minute))

    def tick(self, minute: int) -> str:
        return run_tick(
            self.config,
            self.history_path,
            client=self.client,  # type: ignore[arg-type]
            now=self.T0 + timedelta(minutes=minute),
        ).summaries[0]

    def last(self) -> dict[str, Any]:
        return dict(read_job(self.history_path, self.job.name)[-1].extra or {})


@pytest.mark.parametrize(
    ("reason", "fail_at"),
    [
        ("report_dir_creation_failed", None),
        ("worktree_creation_failed", None),
        ("agent_start_failed", "start"),
        ("agent_not_interactive", "ready"),
        ("agent_prompt_failed", "prompt"),
    ],
)
def test_every_base_fix_failure_exit_notifies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reason: str, fail_at: str | None
) -> None:
    client = _BaseWorkerClient(fail_at=fail_at)
    world = _BaseGateWorld(tmp_path, monkeypatch, client)
    if reason == "report_dir_creation_failed":
        (tmp_path / "state" / "reports").write_text("a file where the dir belongs")
    if reason == "worktree_creation_failed":
        # The second worktree of the run, the fix agent's: its path is already taken.
        taken = world.repo / ".worktrees" / f"fix-{world.run_id(1)}"
        taken.mkdir(parents=True)
        (taken / "in-the-way").write_text("x")

    summary = world.tick(1)

    assert summary == f"a: failed ({reason})"
    assert world.last()["reason"] == reason
    assert client.notifications == [("herdr-routines: a failed", reason, "request")]


def test_base_quota_wall_is_not_an_attempt_and_starts_a_wait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    green = tmp_path / "green"
    client = _BaseWorkerClient(ending="quota")
    world = _BaseGateWorld(
        tmp_path,
        monkeypatch,
        client,
        check=f"test -f {green}",
        agent_kind="opencode",
        max_attempts_per_target=1,
    )

    assert world.tick(1) == "a: failed (quota_exhausted)"
    assert world.last()["reason"] == "quota_exhausted"
    assert len(client.notifications) == 1

    assert "quota_wait" in world.tick(2)
    assert world.last()["reason"] == "quota_wait"
    assert len(client.started) == 1

    world.tick(57)  # the wait is over, and the wall spent no attempt
    assert len(client.started) == 2
    assert len(client.notifications) == 1, "a second wall in a row is silent"

    green.write_text("")
    assert world.tick(113) == "a: done (gate passed)"
    assert world.last()["gate"] == "passed"


def test_a_poll_row_does_not_end_the_quota_streak(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each event-fired run is preceded by its poll's own `done` row."""
    client = _BaseWorkerClient(ending="quota")
    world = _BaseGateWorld(
        tmp_path,
        monkeypatch,
        client,
        agent_kind="opencode",
        cron=None,
        trigger_event=GateCheck(
            kind="github_event", query="prs:labels", repo="o/r", match={"label": "go"}
        ),
    )
    events = [_labelled("evt-1")]
    patch_dispatch(monkeypatch, "poll_github_event", lambda gh, **kw: list(events))

    world.tick(1)
    events.append(_labelled("evt-2"))
    world.tick(61)  # past the wait

    assert len(client.started) == 2
    assert len(client.notifications) == 1, "a second wall in a row is silent"


def _labelled(event_id: str) -> GithubEvent:
    return GithubEvent(
        event_id=event_id,
        number=1,
        title=AuthoredText(None, "t"),
        head_ref=None,
        label="go",
    )


def test_blocked_base_fix_worker_is_blocked_everywhere(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _BaseWorkerClient(ending="blocked")
    world = _BaseGateWorld(tmp_path, monkeypatch, client)

    summary = world.tick(1)

    assert summary == "a: failed (blocked)"
    assert world.last()["reason"] == "blocked"
    assert client.notifications == [("herdr-routines: a failed", "blocked", "request")]


def test_a_retry_after_a_quota_wall_runs_once_the_wait_is_over(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _BaseWorkerClient(ending="quota")
    world = _BaseGateWorld(
        tmp_path,
        monkeypatch,
        client,
        agent_kind="opencode",
        cron="0 6 * * *",
        retry_attempts=1,
        retry_on=("quota_exhausted",),
    )
    assert world.tick(61) == "a: failed (quota_exhausted)"  # 06:01

    for minute in (70, 90, 110):
        assert "quota_wait" in world.tick(minute)
    waits = [
        r
        for r in read_job(world.history_path, "a")
        if (r.extra or {}).get("reason") == "quota_wait"
    ]
    assert len(waits) == 1
    world.tick(117)  # 06:57

    assert len(client.started) == 2


@pytest.mark.parametrize(
    ("ending", "status"), [("quota_settled", "idle"), ("quota_blocked", "blocked")]
)
def test_base_quota_screen_keeps_the_full_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ending: str, status: str
) -> None:
    client = _BaseWorkerClient(ending=ending)
    world = _BaseGateWorld(tmp_path, monkeypatch, client, agent_kind="opencode")

    assert world.tick(1) == "a: failed (quota_exhausted)"

    extra = world.last()
    assert extra["reason"] == "quota_exhausted"
    assert "failure marker matched" in extra["error"]
    assert extra["session_id"] == "ses-base"
    assert extra["final_agent_status"] == status
    assert extra["gate_output_path"]
    assert "failed_checks" in extra
    ((_, body, _),) = client.notifications
    assert "failure marker matched" in (body or "")


# -- issue 109: the fallback model after a quota wall ----------------------------------


def _two_model_base(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, client: _BaseWorkerClient
) -> _BaseGateWorld:
    return _BaseGateWorld(
        tmp_path,
        monkeypatch,
        client,
        agent_kind="opencode",
        model="vendor/first",
        fallback_model="vendor/second",
        notify_policy="always",
    )


@pytest.mark.parametrize("first", ["quota", "quota_settled", "quota_blocked"])
def test_a_walled_base_fix_worker_is_followed_by_one_on_the_fallback_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, first: str
) -> None:
    client = _BaseWorkerClient()
    client.endings = [first, "idle"]
    client.on_prompt = lambda cwd: (Path(cwd) / "leftover.txt").write_text("x")
    world = _two_model_base(tmp_path, monkeypatch, client)

    assert world.tick(1) == "a: done"

    assert world.last()["fallback_model"] == "vendor/second"
    assert world.last()["reason"] == "gate_failed"
    assert client.models == ["vendor/first", "vendor/second"]
    assert [n[1] for n in client.notifications] == ["via fallback_model=vendor/second"]
    assert "quota_wait" not in world.tick(2)


@pytest.mark.parametrize("first", ["quota", "quota_blocked"])
def test_a_walled_base_fix_worker_that_wrote_its_report_gets_no_second_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, first: str
) -> None:
    """The report is its last step, so the work is done."""
    client = _BaseWorkerClient(ending=first)

    def write_report(cwd: str) -> None:
        run_id = Path(cwd).name.removeprefix("fix-")
        report = default_reports_dir() / f"{run_id}.md"
        report.parent.mkdir(parents=True, exist_ok=True)
        report.write_text("fixed, pushed, opened the PR")

    client.on_prompt = write_report
    world = _two_model_base(tmp_path, monkeypatch, client)

    assert world.tick(1) == "a: done"

    assert client.models == ["vendor/first"]
    assert world.last()["reason"] == "gate_failed"
    assert "fallback_model" not in world.last()


def test_two_walled_base_fix_workers_give_one_row_and_start_the_wait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _BaseWorkerClient(ending="quota")
    world = _two_model_base(tmp_path, monkeypatch, client)

    assert world.tick(1) == "a: failed (quota_exhausted)"

    assert world.last()["fallback_model"] == "vendor/second"
    assert "quota_wait" in world.tick(2)
    assert len(client.started) == 2
    rows = read_job(world.history_path, world.job.name)
    assert [r.extra["reason"] for r in rows if r.state == "failed" and r.extra] == [
        "quota_exhausted"
    ]


def test_a_rejected_fallback_prompt_keeps_its_model_on_the_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _BaseWorkerClient()
    client.endings = ["quota", "idle"]

    def reject_the_second(cwd: str) -> None:
        if len(client.models) == 2:
            client.fail_at = "prompt"

    client.on_prompt = reject_the_second
    world = _two_model_base(tmp_path, monkeypatch, client)

    assert world.tick(1) == "a: failed (agent_prompt_failed)"

    assert world.last()["fallback_model"] == "vendor/second"
