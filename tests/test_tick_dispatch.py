"""Behavior tests for tick's review and audit dispatch flows (issue 062).

`_process_job` (for a `kind: review` job, which since issue 076 is a routine with a
multi-target selector) and `_process_audit_job` share one schedule-guard shape (registered,
stale reap, already running, live agent, not due, missed, collapsed, due) that differs only
in the running-record staleness window, so the guards are one table over both kinds. The
cycles behind them (`_run_routine_targets` / `_run_one_target`, `_audit_cycle` /
`_run_audit` / `_dispatch_audit_fix`) run against real local git and a fake herdr / gh,
reusing the fakes of `test_review_scan` and `test_audit_dispatch`.
"""

import json
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from herdr_routines import agent_run, dispatch_common, runner, tick
from herdr_routines.auto_fix import (
    build_audit_agent_name,
    build_gate_worker_agent_name,
    build_review_agent_name,
    build_review_agent_prefix,
    review_target_hash,
)
from herdr_routines.config import GateCheck, Job, RoutinesConfig
from herdr_routines.findings import ledger_path, load_ledger
from herdr_routines.github import GitHubError, ReviewSearch
from herdr_routines.herdr import HerdrCliError, PromptWatchdogKilled
from herdr_routines.history import (
    STALE_MARGIN,
    HistoryExtra,
    HistoryRecord,
    append,
    default_reports_dir,
    read_job,
)
from tests.dispatch_modules import patch_dispatch
from tests.fake_github import FakeGitHub
from tests.test_audit_dispatch import _FakeHerdr, _finding, _git
from tests.test_audit_dispatch import _job as _audit_job
from tests.test_review_scan import (
    ReviewGh,
    ReviewHerdrClient,
    _already_posted,
    _mark_posted,
    _posted,
    _pr,
    _review_job,
    _setup_repo,
)
from tests.test_tick import make_job

NOW = datetime(2026, 10, 12, 9, 0, 0, tzinfo=UTC)
# One cron fire (08:30 UTC) lies between REGISTERED and NOW, 30 minutes late.
REGISTERED = datetime(2026, 10, 11, 12, 0, 0, tzinfo=UTC)
STALE_MARGIN_MS = int(STALE_MARGIN.total_seconds() * 1000)


class GuardClient:
    """The slice of HerdrClient the schedule guards touch."""

    def __init__(
        self,
        *,
        statuses: dict[str, str] | None = None,
        panes: dict[str, tuple[str, str]] | None = None,
    ) -> None:
        self.statuses = statuses or {}
        self.panes = panes or {}
        self.closed: list[str] = []
        self.notifications: list[tuple[str, str | None]] = []

    def agent_statuses(self) -> dict[str, str]:
        return dict(self.statuses)

    def agent_panes_by_status(self) -> dict[str, tuple[str, str]]:
        return dict(self.panes)

    def pane_close(self, pane_id: str) -> None:
        self.closed.append(pane_id)

    def notification_show(
        self, title: str, *, body: str | None = None, sound: str = "none"
    ) -> None:
        self.notifications.append((title, body))


@dataclass(frozen=True, slots=True)
class Kind:
    """What differs between the two flows under the shared guard table."""

    name: str
    make_job: Callable[..., Job]
    process: str
    cycle: str
    # The review cycle writes its own `running` record (after its selector answers); the
    # audit one is handed an occurrence that already has it.
    cycle_writes_running: bool
    # Running-record ages (ms since it started): one that is still inside this kind's
    # staleness window but past a bare `timeout_ms` (so a wrong formula reads it stale),
    # and one past the window.
    inside_age_ms: int
    stale_age_ms: int
    live_agent: Callable[[Job], str]


def _review_kind(tmp_path: Path) -> Kind:
    # window = timeout_ms (60s) * max_workers_per_tick (3) + margin
    return Kind(
        name="review",
        make_job=lambda **over: _review_job(tmp_path, max_workers_per_tick=3, **over),
        process="_process_job",
        cycle="_run_routine_targets",
        cycle_writes_running=True,
        inside_age_ms=STALE_MARGIN_MS + 120_000,
        stale_age_ms=STALE_MARGIN_MS + 200_000,
        live_agent=lambda job: job.agent_name,
    )


def _audit_kind(tmp_path: Path) -> Kind:
    # window = audit.timeout_ms (1.8M) + timeout_ms (2.7M) + margin
    return Kind(
        name="audit",
        # The audit helper's weekly cron is swapped for the review job's daily one so
        # both kinds share the REGISTERED / NOW dates.
        make_job=lambda **over: _audit_job(
            tmp_path / "repo", **{"cron": "30 8 * * *", **over}
        ),
        process="_process_audit_job",
        cycle="_audit_cycle",
        cycle_writes_running=False,
        inside_age_ms=STALE_MARGIN_MS + 3_000_000,
        stale_age_ms=STALE_MARGIN_MS + 4_600_000,
        live_agent=lambda job: build_audit_agent_name(job.name, "any-run"),
    )


@pytest.fixture(params=["review", "audit"])
def kind(request: pytest.FixtureRequest, tmp_path: Path) -> Kind:
    return {"review": _review_kind, "audit": _audit_kind}[request.param](tmp_path)


@pytest.fixture
def history(tmp_path: Path) -> Path:
    return tmp_path / "history.jsonl"


@pytest.fixture
def cycle_calls(kind: Kind, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Replace the kind's cycle with a recorder of the run_ids it is handed."""
    calls: list[str] = []

    def _cycle(
        job: Job,
        history_path: Path,
        occ: tick.Occurrence | None = None,
        *,
        run_id: str | None = None,
        **kw: Any,
    ) -> Any:
        occ = occ or kw.get("occurrence")
        if occ is not None:
            run_id = occ.run_id
            if kind.cycle_writes_running:
                tick._append_running(job, history_path, occ, now=NOW)
        assert run_id is not None
        calls.append(run_id)
        return f"{job.name}: cycle ran", False

    patch_dispatch(monkeypatch, kind.cycle, _cycle)
    return calls


def _process(
    kind: Kind, job: Job, history: Path, client: GuardClient
) -> tuple[str, bool]:
    return getattr(tick, kind.process)(
        job,
        history,
        client=client,
        now=NOW,
    )


def _seed(
    history: Path,
    job: Job,
    *,
    running_age_ms: int | None = None,
    run_id: str = "run-old",
) -> None:
    append(history, HistoryRecord(ts=REGISTERED, job=job.name, state="registered"))
    if running_age_ms is not None:
        append(
            history,
            HistoryRecord(
                ts=NOW - timedelta(milliseconds=running_age_ms),
                job=job.name,
                state="running",
                run_id=run_id,
            ),
        )


def _states(history: Path, job: Job) -> list[str]:
    return [r.state for r in read_job(history, job.name)]


def test_first_sight_registers_without_dispatch(
    kind: Kind, history: Path, cycle_calls: list[str]
) -> None:
    job = kind.make_job()

    summary, failed = _process(kind, job, history, GuardClient())

    assert (summary, failed) == (f"{job.name}: registered", False)
    assert _states(history, job) == ["registered"]
    assert cycle_calls == []


def test_running_record_inside_the_kinds_window_blocks_the_tick(
    kind: Kind, history: Path, cycle_calls: list[str]
) -> None:
    job = kind.make_job()
    _seed(history, job, running_age_ms=kind.inside_age_ms)

    summary, failed = _process(kind, job, history, GuardClient())

    assert (summary, failed) == (f"{job.name}: skipped (already running)", False)
    assert _states(history, job) == ["registered", "running"]
    assert cycle_calls == []


def test_stale_running_record_is_interrupted_and_nothing_is_reaped_on_a_live_boot(
    kind: Kind, history: Path, cycle_calls: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    job = kind.make_job()
    _seed(history, job, running_age_ms=kind.stale_age_ms)
    # The host booted before the stale run started, so its agents are not restored ones.
    patch_dispatch(
        monkeypatch,
        "system_boot_epoch",
        lambda: (REGISTERED - timedelta(days=1)).timestamp(),
    )
    client = GuardClient(panes={job.agent_name: ("blocked", "w1:p1")})

    _process(kind, job, history, client)

    stale = read_job(history, job.name)[-1]
    assert stale.state == "interrupted_unknown"
    assert stale.run_id == "run-old"
    assert stale.extra is not None
    assert stale.extra["reason"] == "stale_running_record"
    assert "reaped_agents" not in stale.extra
    assert client.closed == []


def test_stale_running_record_reaps_the_agents_a_reboot_restored(
    kind: Kind, history: Path, cycle_calls: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    # `workspace: root` jobs never reap (their pane is the ambient workspace).
    job = kind.make_job(workspace="worktree")
    _seed(history, job, running_age_ms=kind.stale_age_ms)
    patch_dispatch(monkeypatch, "system_boot_epoch", lambda: NOW.timestamp())
    client = GuardClient(
        panes={
            job.agent_name: ("blocked", "w1:p7"),
            "rt-unrelated-job": ("blocked", "w1:p8"),
        }
    )

    _process(kind, job, history, client)

    stale = read_job(history, job.name)[-1]
    assert stale.state == "interrupted_unknown"
    assert stale.extra is not None
    assert stale.extra["reaped_agents"] == [job.agent_name]
    assert client.closed == ["w1:p7"]


def test_live_agent_skips_the_tick_and_records_why(
    kind: Kind, history: Path, cycle_calls: list[str]
) -> None:
    job = kind.make_job()
    _seed(history, job)
    client = GuardClient(statuses={kind.live_agent(job): "working"})

    summary, failed = _process(kind, job, history, client)

    assert (summary, failed) == (f"{job.name}: skipped (agent already live)", False)
    skipped = read_job(history, job.name)[-1]
    assert skipped.state == "skipped"
    assert skipped.extra is not None
    assert skipped.extra["reason"] == "agent_name_live"
    assert cycle_calls == []


def test_not_due_writes_nothing(
    kind: Kind, history: Path, cycle_calls: list[str]
) -> None:
    job = kind.make_job()
    # Registered after this morning's 08:30 fire: nothing is due yet.
    append(
        history,
        HistoryRecord(ts=NOW - timedelta(minutes=15), job=job.name, state="registered"),
    )

    summary, failed = _process(kind, job, history, GuardClient())

    assert (summary, failed) == (f"{job.name}: not due", False)
    assert _states(history, job) == ["registered"]
    assert cycle_calls == []


@pytest.mark.parametrize("on_missed", ["log", "notify"])
def test_missed_occurrence_is_recorded_and_notifies_only_when_asked(
    kind: Kind, history: Path, cycle_calls: list[str], on_missed: str
) -> None:
    # The 08:30 fire is 30 minutes late; a 10 minute catch-up window misses it.
    job = kind.make_job(catch_up_minutes=10, on_missed=on_missed)
    _seed(history, job)
    client = GuardClient()

    summary, failed = _process(kind, job, history, client)

    assert (summary, failed) == (f"{job.name}: missed", False)
    missed = read_job(history, job.name)[-1]
    assert missed.state == "missed"
    assert missed.extra is not None
    assert missed.extra["reason"] == "outside_catch_up_window"
    assert missed.extra["occurrence"] == "2026-10-12T08:30:00+00:00"
    assert client.notifications == (
        [(f"herdr-routines: {job.name} missed", "outside catch-up window")]
        if on_missed == "notify"
        else []
    )
    assert cycle_calls == []


def test_missed_occurrence_records_how_many_earlier_ones_were_skipped(
    kind: Kind, history: Path, cycle_calls: list[str]
) -> None:
    job = kind.make_job(catch_up_minutes=10)
    append(
        history,
        HistoryRecord(
            ts=datetime(2026, 10, 9, 12, 0, tzinfo=UTC),
            job=job.name,
            state="registered",
        ),
    )

    _process(kind, job, history, GuardClient())

    missed = read_job(history, job.name)[-1]
    assert missed.state == "missed"
    assert missed.extra is not None
    assert missed.extra["skipped_occurrences"] == 2
    assert cycle_calls == []


def test_due_tick_records_running_and_hands_the_run_id_to_the_cycle(
    kind: Kind, history: Path, cycle_calls: list[str]
) -> None:
    job = kind.make_job()
    _seed(history, job)

    summary, failed = _process(kind, job, history, GuardClient())

    assert (summary, failed) == (f"{job.name}: cycle ran", False)
    running = read_job(history, job.name)[-1]
    assert running.state == "running"
    assert running.run_id is not None
    assert running.extra is not None
    assert running.extra["scheduled_for"] == "2026-10-12T08:30:00+00:00"
    assert running.extra["late_seconds"] == 1800.0
    assert cycle_calls == [running.run_id]


def test_earlier_occurrences_collapse_into_one_missed_record_before_the_run(
    kind: Kind, history: Path, cycle_calls: list[str]
) -> None:
    job = kind.make_job()
    # Three fires (Oct 10, 11, 12) since the last finished run: the first two collapse.
    # A never-run job does not collapse (its registration is only a scheduler watermark).
    append(
        history,
        HistoryRecord(
            ts=datetime(2026, 10, 9, 12, 0, tzinfo=UTC),
            job=job.name,
            state="done",
        ),
    )

    _process(kind, job, history, GuardClient())

    records = read_job(history, job.name)
    assert [r.state for r in records] == ["done", "missed", "running"]
    collapsed = records[1].extra
    assert collapsed is not None
    assert collapsed["reason"] == "collapsed_earlier_occurrences"
    assert collapsed["skipped_occurrences"] == 2
    assert collapsed["skipped_first"] == "2026-10-10T08:30:00+00:00"
    assert collapsed["skipped_last"] == "2026-10-11T08:30:00+00:00"
    assert cycle_calls == [records[2].run_id]


def test_process_job_treats_a_review_job_like_any_routine(
    tmp_path: Path, history: Path
) -> None:
    job = _review_job(tmp_path)

    summary, failed = tick._process_job(
        job,
        history,
        client=GuardClient(),  # type: ignore[arg-type]
        now=NOW,
    )

    # A review job is a routine: first sight registers it, like every other routine.
    assert (summary, failed) == (f"{job.name}: registered", False)
    assert _states(history, job) == ["registered"]


# -- review cycle and per-target dispatch ----------------------------------------------


@dataclass(slots=True)
class ReviewEnv:
    job: Job
    gh: FakeGitHub
    repo_infos: dict[tuple[str, str], dict[str, str] | None]
    client: ReviewHerdrClient
    history: Path
    checkout: Path

    def run(self) -> tuple[str, bool]:
        return tick._process_job(
            self.job,
            self.history,
            client=self.client,  # type: ignore[arg-type]
            now=NOW,
        )

    @property
    def worktree_root(self) -> Path:
        return self.checkout / ".worktrees"

    def target_records(self) -> list[HistoryRecord]:
        return [
            r
            for r in read_job(self.history, self.job.name)
            if r.extra and "target_key" in r.extra and r.state != "running"
        ]

    def run_id(self) -> str:
        running = [
            r for r in read_job(self.history, self.job.name) if r.state == "running"
        ]
        assert running[-1].run_id is not None
        return running[-1].run_id


def _review_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    prs: tuple[Any, ...],
    client: Callable[[FakeGitHub], ReviewHerdrClient] | None = None,
    head_branch: str = "feature-x",
    **job_over: Any,
) -> ReviewEnv:
    """A due review job over a real `acme/widgets` clone, with gh and herdr faked.
    The default herdr fake plays a worker that posts its review."""
    monkeypatch.setenv("HERDR_PLUGIN_STATE_DIR", str(tmp_path / "state"))
    base = tmp_path / "state" / "repos"
    origin, checkout = _setup_repo(tmp_path, "acme", "widgets", head_branch, base)
    job = _review_job(tmp_path, **job_over)
    repo_infos: dict[tuple[str, str], dict[str, str] | None] = {
        ("acme", "widgets"): {"clone_url": str(origin), "default_branch": "main"}
    }
    gh = ReviewGh(prs=prs, repo_infos=repo_infos)
    patch_dispatch(monkeypatch, "RealGhClient", lambda: gh)
    history = tmp_path / "history.jsonl"
    append(history, HistoryRecord(ts=REGISTERED, job=job.name, state="registered"))
    return ReviewEnv(
        job=job,
        gh=gh,
        repo_infos=repo_infos,
        client=client(gh) if client else ReviewHerdrClient(on_prompt=_mark_posted(gh)),
        history=history,
        checkout=checkout,
    )


def _raises(exc: Exception) -> Callable[..., Any]:
    def _raise(*_a: Any, **_kw: Any) -> Any:
        raise exc

    return _raise


def test_review_flow_dispatches_the_oldest_target_and_reports_every_skip_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Oldest first: #1 is at its attempt budget, #2 already carries a trusted review
    # marker, #3 is dispatched, #4 is over the one-worker cap.
    env = _review_env(
        tmp_path,
        monkeypatch,
        prs=tuple(_pr(n, created_at=f"2026-10-0{n}T00:00:00Z") for n in (1, 2, 3, 4)),
        max_workers_per_tick=1,
    )
    _already_posted(env.gh, "acme/widgets#2")
    append(
        env.history,
        HistoryRecord(
            ts=REGISTERED,
            job=env.job.name,
            state="done",
            run_id="review-my-prs-20261011T083000Z",
            extra={"target_key": "acme/widgets#1"},
        ),
    )

    summary, failed = env.run()

    assert failed is False
    assert summary == (
        "review-my-prs: done (enumerated=4, candidates=4, dispatched=1, "
        "skipped=3, failed=0, repos_failed=0)"
    )
    run_id = env.run_id()
    target_done = [r for r in env.target_records() if r.run_id == run_id]
    assert len(target_done) == 1
    record = target_done[0]
    assert record.state == "done"
    assert record.extra is not None
    h6 = review_target_hash(env.job.name, "acme/widgets#3")
    assert record.extra["target_key"] == "acme/widgets#3"
    assert record.extra["pr_number"] == 3
    assert record.extra["select_mode"] == "author"
    assert record.extra["headRefName"] == "feature-x"
    assert record.extra["attempt"] == 0
    assert record.extra["verified"] is True
    assert record.extra["agent"] == build_review_agent_name(
        env.job.name, "acme/widgets#3", run_id
    )
    assert record.extra["pane_id"] == "w1:p1"
    assert record.extra["report_path"] == str(
        default_reports_dir() / f"auto-review-{run_id}-{h6}.md"
    )
    aggregate = read_job(env.history, env.job.name)[-1]
    assert aggregate.state == "done"
    assert aggregate.extra is not None
    assert aggregate.extra["gate"] == "passed"
    assert aggregate.extra["target"] == "pr"
    assert (
        aggregate.extra["enumerated"],
        aggregate.extra["candidates"],
        aggregate.extra["dispatched"],
        aggregate.extra["skipped"],
        aggregate.extra["failed"],
        aggregate.extra["repos_failed"],
    ) == (4, 4, 1, 3, 0, 0)
    report = (default_reports_dir() / f"review-{run_id}.md").read_text()
    for reason in ("max_attempts_exceeded", "review_already_posted", "over_cap"):
        assert reason in report
    assert env.client.started == [record.extra["agent"]]
    assert env.client.notifications == [
        ("herdr-routines: review-my-prs done", None, "done")
    ]


def test_review_flow_fails_closed_when_gh_has_no_login(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _review_env(tmp_path, monkeypatch, prs=(_pr(1),))
    env.gh.on["api_user"] = _raises(RuntimeError("gh: not logged in"))

    summary, failed = env.run()

    assert (summary, failed) == ("review-my-prs: failed (gh_auth_missing)", True)
    record = read_job(env.history, env.job.name)[-1]
    assert record.state == "failed"
    assert record.extra is not None
    assert record.extra["reason"] == "gh_auth_missing"
    assert record.extra["error"] == "gh: not logged in"
    assert env.gh.search_calls == []
    assert env.client.notifications == [
        ("herdr-routines: review-my-prs failed", "gh_auth_missing", "request")
    ]


def test_review_flow_isolates_a_repo_whose_info_cannot_be_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # `acme/gadgets` has no repo_info entry, so gh answers None for it.
    env = _review_env(
        tmp_path,
        monkeypatch,
        prs=(
            _pr(1, repo="acme/gadgets", created_at="2026-10-01T00:00:00Z"),
            _pr(2, created_at="2026-10-02T00:00:00Z"),
        ),
    )

    summary, failed = env.run()

    assert failed is True
    assert summary == (
        "review-my-prs: failed (enumerated=2, candidates=2, dispatched=1, "
        "skipped=0, failed=1, repos_failed=1)"
    )
    # Only the readable repo's target got a per-target record.
    assert [r.extra["target_key"] for r in env.target_records() if r.extra] == [
        "acme/widgets#2"
    ]
    aggregate = read_job(env.history, env.job.name)[-1]
    assert aggregate.state == "failed"
    assert aggregate.extra is not None
    assert aggregate.extra["gate"] == "failed"
    assert aggregate.extra["repos_failed"] == 1
    report = (default_reports_dir() / f"review-{env.run_id()}.md").read_text()
    assert "repo_info_failed" in report
    assert env.client.notifications == [
        (
            "herdr-routines: review-my-prs failed",
            "1 dispatched, 1 failed, 0 skipped",
            "request",
        )
    ]


def test_review_flow_starts_no_other_target_after_a_quota_wall(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    walled = {"now": True}

    def on_prompt(text: str) -> None:
        if walled["now"]:
            raise PromptWatchdogKilled(
                "failure marker matched",
                marker="Free usage exceeded",
                screen_text="Error: Free usage exceeded",
            )
        _mark_posted(env.gh)(text)

    env = _review_env(
        tmp_path,
        monkeypatch,
        prs=(
            _pr(1, repo="acme/gadgets", created_at="2026-10-01T00:00:00Z"),
            _pr(2, created_at="2026-10-02T00:00:00Z"),
            _pr(3, created_at="2026-10-03T00:00:00Z"),
        ),
        client=lambda _gh: ReviewHerdrClient(on_prompt=on_prompt),
    )
    origin, _ = _setup_repo(
        tmp_path, "acme", "gadgets", "feature-x", tmp_path / "state" / "repos"
    )
    env.repo_infos[("acme", "gadgets")] = {
        "clone_url": str(origin),
        "default_branch": "main",
    }

    summary, failed = env.run()

    assert failed is True
    assert len(env.client.started) == 1
    assert [
        (r.state, r.extra["target_key"]) for r in env.target_records() if r.extra
    ] == [("failed", "acme/gadgets#1")]
    assert summary.startswith("review-my-prs: failed (")
    assert "dispatched=0, skipped=2, failed=1" in summary
    assert read_job(env.history, env.job.name)[-1].state == "failed"
    run_id = env.target_records()[0].run_id
    report = (default_reports_dir() / f"review-{run_id}.md").read_text()
    assert report.count("quota_held_back") == 2

    walled["now"] = False
    tick._process_job(
        env.job,
        env.history,
        client=env.client,  # type: ignore[arg-type]
        now=NOW + timedelta(days=1),
    )
    # The walled target now goes last.
    assert [r.extra["target_key"] for r in env.target_records()[1:] if r.extra] == [
        "acme/widgets#2",
        "acme/widgets#3",
        "acme/gadgets#1",
    ]


@pytest.mark.parametrize(
    ("walled_repo", "cap"),
    [
        pytest.param("acme/widgets", 1, id="cap-of-one"),
        pytest.param("acme/gadgets", 5, id="repo-that-sorts-first"),
    ],
)
def test_review_flow_lets_the_others_go_before_a_walled_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, walled_repo: str, cap: int
) -> None:
    walled = f"{walled_repo}#1"

    def on_prompt(text: str) -> None:
        if walled in text:
            raise PromptWatchdogKilled(
                "failure marker matched",
                marker="Free usage exceeded",
                screen_text="Error: Free usage exceeded",
            )
        _mark_posted(env.gh)(text)

    env = _review_env(
        tmp_path,
        monkeypatch,
        prs=(
            _pr(1, repo=walled_repo, created_at="2026-10-01T00:00:00Z"),
            _pr(2, created_at="2026-10-02T00:00:00Z"),
        ),
        client=lambda _gh: ReviewHerdrClient(on_prompt=on_prompt),
        max_workers_per_tick=cap,
    )
    if walled_repo != "acme/widgets":
        origin, _ = _setup_repo(
            tmp_path, "acme", "gadgets", "feature-x", tmp_path / "state" / "repos"
        )
        env.repo_infos[("acme", "gadgets")] = {
            "clone_url": str(origin),
            "default_branch": "main",
        }

    env.run()
    tick._process_job(
        env.job,
        env.history,
        client=env.client,  # type: ignore[arg-type]
        now=NOW + timedelta(days=1),
    )

    second_run_first = env.target_records()[1]
    assert second_run_first.extra is not None
    assert (second_run_first.state, second_run_first.extra["target_key"]) == (
        "done",
        "acme/widgets#2",
    )


def test_review_flow_forgets_a_wall_only_after_another_target_has_had_a_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def on_prompt(text: str) -> None:
        if "acme/widgets#1" in text:
            raise PromptWatchdogKilled(
                "failure marker matched",
                marker="Free usage exceeded",
                screen_text="Error: Free usage exceeded",
            )
        _mark_posted(env.gh)(text)

    env = _review_env(
        tmp_path,
        monkeypatch,
        prs=(
            _pr(1, created_at="2026-10-01T00:00:00Z"),
            _pr(2, created_at="2026-10-02T00:00:00Z"),
        ),
        client=lambda _gh: ReviewHerdrClient(on_prompt=on_prompt),
        max_workers_per_tick=1,
        # The healthy PR must still be in the queue on the third run.
        max_attempts_per_target=3,
    )

    def run_after(hours: int) -> None:
        # As after new commits: the healthy PR is up for review again.
        _posted(env.gh).clear()
        tick._process_job(
            env.job,
            env.history,
            client=env.client,  # type: ignore[arg-type]
            now=NOW + timedelta(hours=hours),
        )

    env.run()
    run_after(25)
    run_after(50)

    assert [r.extra["target_key"] for r in env.target_records() if r.extra] == [
        "acme/widgets#1",
        "acme/widgets#2",
        "acme/widgets#1",
    ]


def test_review_target_with_a_live_agent_is_skipped_not_redispatched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    live = build_review_agent_prefix("review-my-prs", "acme/widgets#1") + "-earlier"
    env = _review_env(
        tmp_path,
        monkeypatch,
        prs=(_pr(1),),
        client=lambda gh: ReviewHerdrClient(statuses={live: "working"}),
    )

    summary, failed = env.run()

    assert failed is False
    assert "dispatched=0, skipped=1, failed=0" in summary
    (record,) = env.target_records()
    assert record.state == "skipped"
    assert record.extra is not None
    assert record.extra["reason"] == "agent_live"
    assert record.extra["attempt"] == 0
    assert record.extra["pane_id"] is None
    assert record.extra["verified"] is None
    assert env.client.tabs == []
    assert env.client.started == []


class _StatusesUnreachable(ReviewHerdrClient):
    def agent_statuses(self) -> dict[str, str]:
        raise HerdrCliError("herdr unreachable", exit_code=1)


def test_review_live_agent_guard_fails_open_when_herdr_is_unreachable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _review_env(
        tmp_path,
        monkeypatch,
        prs=(_pr(1),),
        client=lambda gh: _StatusesUnreachable(on_prompt=_mark_posted(gh)),
    )

    _summary, failed = env.run()

    assert failed is False
    (record,) = env.target_records()
    assert record.state == "done"
    assert record.extra is not None
    assert record.extra["verified"] is True


def test_review_target_whose_head_ref_cannot_be_fetched_is_worktree_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _review_env(tmp_path, monkeypatch, prs=(_pr(1, head_ref="gone-branch"),))

    _summary, failed = env.run()

    assert failed is True
    (record,) = env.target_records()
    assert record.state == "failed"
    assert record.extra is not None
    assert record.extra["reason"] == "worktree_failed"
    assert str(record.extra["error"]).startswith("git fetch failed")
    assert record.extra["verified"] is False
    assert record.extra["agent"] is None
    assert env.client.tabs == []
    assert not (env.worktree_root / "review-pr1").exists()


def test_review_target_whose_worktree_cannot_be_added_is_worktree_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _review_env(tmp_path, monkeypatch, prs=(_pr(1),))
    # A regular file where the `.worktrees` directory belongs: the fetch succeeds,
    # `git worktree add` cannot create its target.
    env.worktree_root.write_text("not a directory\n")

    _summary, failed = env.run()

    assert failed is True
    (record,) = env.target_records()
    assert record.extra is not None
    assert record.extra["reason"] == "worktree_failed"
    assert str(record.extra["error"]).startswith("git worktree add failed")
    assert env.client.tabs == []


class _TabCreateFails(ReviewHerdrClient):
    def tab_create(self, *, cwd: Any, label: Any = None) -> str:
        raise HerdrCliError("tab_create refused", exit_code=1)


class _AgentStartFails(ReviewHerdrClient):
    def agent_start(self, **_kw: Any) -> None:
        raise HerdrCliError("agent_start refused", exit_code=1)


@pytest.mark.parametrize(
    ("client_cls", "pane_id", "reason", "error"),
    [
        (_TabCreateFails, None, "pane_creation_failed", "tab_create refused"),
        (_AgentStartFails, "w1:p1", "agent_start_failed", "agent_start refused"),
    ],
)
def test_review_agent_that_cannot_be_started_fails_and_closes_its_pane(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    client_cls: type[ReviewHerdrClient],
    pane_id: str | None,
    reason: str,
    error: str,
) -> None:
    env = _review_env(
        tmp_path,
        monkeypatch,
        prs=(_pr(1),),
        client=lambda gh: client_cls(on_prompt=_mark_posted(gh)),
    )

    _summary, failed = env.run()

    assert failed is True
    (record,) = env.target_records()
    assert record.state == "failed"
    assert record.extra is not None
    assert record.extra["reason"] == reason
    assert error in str(record.extra["error"])
    assert record.extra["pane_id"] == pane_id
    assert record.extra["verified"] is False
    assert env.client.closed == ([pane_id] if pane_id else [])
    assert env.client.prompt_texts == []
    assert not (env.worktree_root / "review-pr1").exists()


def test_review_agent_that_never_gets_ready_is_recorded_as_agent_not_interactive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Same reason as the audit flow and docs/failure-reaping.md for an exhausted
    # readiness poll; still counted as a failed review target.
    monkeypatch.setattr(agent_run, "READY_POLL_INTERVAL_S", 0.0)
    env = _review_env(
        tmp_path,
        monkeypatch,
        prs=(_pr(1),),
        client=lambda gh: ReviewHerdrClient(ready=False),
        start_timeout_ms=10,
    )

    _summary, failed = env.run()

    assert failed is True
    (record,) = env.target_records()
    assert record.extra is not None
    assert record.extra["reason"] == "agent_not_interactive"
    assert record.extra["pane_id"] == "w1:p1"
    assert env.client.closed == ["w1:p1"]
    assert env.client.prompt_texts == []
    assert not (env.worktree_root / "review-pr1").exists()


def test_review_agent_whose_prompt_fails_is_recorded_as_agent_prompt_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(agent_run, "PROMPT_RETRY_DELAYS_S", ())
    env = _review_env(
        tmp_path,
        monkeypatch,
        prs=(_pr(1),),
        client=lambda gh: ReviewHerdrClient(
            on_prompt=_raises(HerdrCliError("agent crashed", exit_code=1))
        ),
    )

    _summary, failed = env.run()

    assert failed is True
    (record,) = env.target_records()
    assert record.state == "failed"
    assert record.extra is not None
    assert record.extra["reason"] == "agent_prompt_failed"
    assert "agent crashed" in str(record.extra["error"])
    assert record.extra["pane_id"] == "w1:p1"
    assert env.client.closed == ["w1:p1"]
    assert not (env.worktree_root / "review-pr1").exists()


def test_review_job_prompt_replaces_the_engine_prompt_with_placeholders_resolved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _review_env(
        tmp_path,
        monkeypatch,
        prs=(_pr(1),),
        prompt="Review $ROUTINE_JOB run $ROUTINE_RUN_ID, write $ROUTINE_REPORT",
    )

    env.run()

    run_id = env.run_id()
    report = default_reports_dir() / (
        f"auto-review-{run_id}-{review_target_hash(env.job.name, 'acme/widgets#1')}.md"
    )
    assert env.client.prompt_texts == [
        f"Review review-my-prs run {run_id}, write {report}"
    ]


# -- audit run and fix dispatch ---------------------------------------------------------

AUDIT_RUN_ID = "audit-type-health-20261012T083000Z"
AUDIT_JOB = "audit-type-health"
AUDIT_AGENT = build_audit_agent_name(AUDIT_JOB, AUDIT_RUN_ID)
FIX_AGENT = build_gate_worker_agent_name(AUDIT_JOB, AUDIT_RUN_ID)


@pytest.fixture
def state_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    state = tmp_path / "state"
    monkeypatch.setenv("HERDR_PLUGIN_STATE_DIR", str(state))
    return state


@pytest.fixture
def audit_repo(
    tmp_path: Path, state_env: Path, monkeypatch: pytest.MonkeyPatch
) -> Path:
    """A real one-commit git repo on `main`. `ensure_repo` is stubbed (there is no
    remote); the tests that need it to fail replace the stub."""
    path = tmp_path / "repo"
    path.mkdir()
    _git(path, "init", "-q", "-b", "main")
    (path / "a.php").write_text("<?php\n")
    _git(path, "add", ".")
    _git(
        path,
        "-c",
        "user.name=t",
        "-c",
        "user.email=t@example.com",
        "commit",
        "-q",
        "-m",
        "init",
    )
    patch_dispatch(monkeypatch, "ensure_repo", lambda job: job.repo)
    return path


def _due_audit_job(repo: Path, history: Path, **over: Any) -> Job:
    job = _audit_job(repo, **{"cron": "30 8 * * *", **over})
    append(history, HistoryRecord(ts=REGISTERED, job=job.name, state="registered"))
    return job


def _run_audit_job(job: Job, history: Path, client: _FakeHerdr) -> tuple[str, bool]:
    return tick._process_audit_job(
        job,
        history,
        client=client,  # type: ignore[arg-type]
        now=NOW,
    )


def _auditor(
    findings: list[dict[str, str]], *, fix_status: str = "idle"
) -> Callable[[Any], str]:
    """The audit agent writes its manifest; the fix worker settles with `fix_status`."""

    def on_prompt(agent: Any) -> str:
        if agent.name != AUDIT_AGENT:
            return fix_status
        manifest = default_reports_dir() / f"{AUDIT_RUN_ID}-findings.json"
        manifest.parent.mkdir(parents=True, exist_ok=True)
        manifest.write_text(
            json.dumps({"version": 1, "check": "type-health", "findings": findings})
        )
        return "idle"

    return on_prompt


def _last_audit(history: Path) -> tuple[HistoryRecord, Mapping[str, Any]]:
    record = read_job(history, AUDIT_JOB)[-1]
    return record, record.extra or {}


def _worktree(repo: Path, prefix: str) -> Path:
    return repo / ".worktrees" / f"{prefix}-{AUDIT_RUN_ID}"


class _NotReady(_FakeHerdr):
    """Every agent starts but never reports interactive."""

    def agent_interactive_ready(self, target: str) -> bool:
        return False


class _FixNotReady(_FakeHerdr):
    """Only the fix worker never reports interactive."""

    def agent_interactive_ready(self, target: str) -> bool:
        return target != FIX_AGENT


@pytest.fixture
def fast_waits(monkeypatch: pytest.MonkeyPatch) -> None:
    """Collapse the ready-poll sleep and the prompt retry backoff."""
    monkeypatch.setattr(agent_run, "READY_POLL_INTERVAL_S", 0.0)
    monkeypatch.setattr(agent_run, "PROMPT_RETRY_DELAYS_S", ())


def test_audit_flow_runs_the_audit_then_one_fix_worker_in_their_own_worktrees(
    audit_repo: Path, history: Path
) -> None:
    job = _due_audit_job(audit_repo, history)
    client = _FakeHerdr(_auditor([_finding(1), _finding(2)]))

    summary, failed = _run_audit_job(job, history, client)

    assert (summary, failed) == ("audit-type-health: done (fix_dispatched)", False)
    records = read_job(history, AUDIT_JOB)
    assert [r.state for r in records] == ["registered", "running", "done"]
    assert records[1].run_id == AUDIT_RUN_ID
    assert records[1].extra is not None
    assert records[1].extra["scheduled_for"] == "2026-10-12T08:30:00+00:00"
    extra = records[2].extra
    assert extra is not None
    branch = runner.build_branch_name(AUDIT_JOB, AUDIT_RUN_ID)
    assert extra["gate"] == "fix_dispatched"
    assert extra["target"] == "base"
    assert (extra["findings_total"], extra["new"], extra["dispatched"]) == (2, 2, 2)
    assert isinstance(ids := extra["dispatched_ids"], list)
    assert len(ids) == 2
    assert extra["branch"] == extra["gate_branch"] == branch
    assert extra["agent_name"] == FIX_AGENT
    assert extra["final_agent_status"] == "idle"
    assert extra["session_id"] == f"ses-{FIX_AGENT}"
    assert extra["report_path"] == str(default_reports_dir() / f"{AUDIT_RUN_ID}.md")
    # The audit and the fix worker each ran in a worktree of their own, both gone now.
    audit, fix = client.agents
    assert (audit.name, audit.cwd) == (AUDIT_AGENT, _worktree(audit_repo, "audit"))
    assert (fix.name, fix.cwd) == (FIX_AGENT, _worktree(audit_repo, "audit-fix"))
    assert not _worktree(audit_repo, "audit").exists()
    assert not _worktree(audit_repo, "audit-fix").exists()
    # The worker settled, so its findings are handed off, not owed another dispatch.
    ledger = load_ledger(ledger_path(AUDIT_JOB))
    assert ledger is not None
    assert {(e.attempts, e.queued) for e in ledger.entries.values()} == {(1, False)}
    assert client.notifications == ["herdr-routines: audit-type-health fix_dispatched"]


@pytest.mark.parametrize(
    ("has_git_dir", "reason"),
    [(False, "clone_failed"), (True, "repo_sync_failed")],
)
def test_audit_repo_that_cannot_be_prepared_fails_before_any_agent_starts(
    tmp_path: Path,
    state_env: Path,
    history: Path,
    monkeypatch: pytest.MonkeyPatch,
    has_git_dir: bool,
    reason: str,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    if has_git_dir:
        (repo / ".git").mkdir()
    patch_dispatch(monkeypatch, "ensure_repo", _raises(RuntimeError("sync exploded")))
    job = _due_audit_job(repo, history)
    client = _FakeHerdr()

    summary, failed = _run_audit_job(job, history, client)

    assert (summary, failed) == (f"audit-type-health: failed ({reason})", True)
    record, extra = _last_audit(history)
    assert record.state == "failed"
    assert extra["reason"] == reason
    assert extra["error"] == "sync exploded"
    assert extra["gate"] == "failed"
    assert extra["target"] == "base"
    assert extra["report_written"] is False
    assert extra["report_path"] == str(default_reports_dir() / f"{AUDIT_RUN_ID}.md")
    assert client.agents == []
    assert client.notifications == ["herdr-routines: audit-type-health failed"]


def test_audit_whose_base_cannot_be_checked_out_fails_with_worktree_creation_failed(
    audit_repo: Path, history: Path
) -> None:
    job = _due_audit_job(audit_repo, history, base="no-such-ref")
    client = _FakeHerdr()

    summary, failed = _run_audit_job(job, history, client)

    assert (summary, failed) == (
        "audit-type-health: failed (worktree_creation_failed)",
        True,
    )
    _record, extra = _last_audit(history)
    assert extra["reason"] == "worktree_creation_failed"
    assert "git worktree add failed" in extra["error"]
    assert client.agents == []


@pytest.mark.parametrize(
    ("client_factory", "reason", "final_status", "error"),
    [
        pytest.param(
            lambda: _FakeHerdr(fail_start=lambda name: True),
            "agent_start_failed",
            None,
            "could not start",
            id="start_raises",
        ),
        pytest.param(
            lambda: _NotReady(),
            "agent_not_interactive",
            None,
            None,
            id="never_interactive",
        ),
        pytest.param(
            lambda: _FakeHerdr(_raises(RuntimeError("agent crashed"))),
            "agent_prompt_failed",
            None,
            "agent crashed",
            id="prompt_raises",
        ),
        pytest.param(
            lambda: _FakeHerdr(lambda agent: "blocked"),
            "agent_prompt_failed",
            "blocked",
            None,
            id="settles_blocked",
        ),
    ],
)
def test_audit_agent_that_fails_ends_the_run_without_a_fix_worker(
    audit_repo: Path,
    history: Path,
    fast_waits: None,
    client_factory: Callable[[], _FakeHerdr],
    reason: str,
    final_status: str | None,
    error: str | None,
) -> None:
    job = _due_audit_job(audit_repo, history, start_timeout_ms=10)
    client = client_factory()

    summary, failed = _run_audit_job(job, history, client)

    assert (summary, failed) == (f"audit-type-health: failed ({reason})", True)
    record, extra = _last_audit(history)
    assert record.state == "failed"
    assert extra["reason"] == reason
    assert extra["phase"] == "audit"
    assert extra["agent_name"] == AUDIT_AGENT
    assert extra["pane_id"] == "w1:p1"
    assert extra["final_agent_status"] == final_status
    if error is None:
        assert extra["error"] is None
    else:
        assert error in extra["error"]
    assert extra["report_written"] is False
    assert FIX_AGENT not in [a.name for a in client.agents]
    assert not _worktree(audit_repo, "audit").exists()
    assert client.notifications == ["herdr-routines: audit-type-health failed"]


def test_audit_fix_that_cannot_get_a_worktree_still_spends_the_attempt(
    audit_repo: Path, history: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_add = dispatch_common._add_worktree

    def add_worktree(repo: Path, wt_path: Path, base: str) -> None:
        if wt_path.name.startswith("audit-fix-"):
            raise RuntimeError("git worktree add failed: simulated")
        real_add(repo, wt_path, base)

    patch_dispatch(monkeypatch, "_add_worktree", add_worktree)
    job = _due_audit_job(audit_repo, history)
    client = _FakeHerdr(_auditor([_finding(1)]))

    summary, failed = _run_audit_job(job, history, client)

    assert (summary, failed) == (
        "audit-type-health: failed (worktree_creation_failed)",
        True,
    )
    _record, extra = _last_audit(history)
    assert extra["gate"] == "fix_dispatched"
    assert extra["reason"] == "worktree_creation_failed"
    assert "simulated" in extra["error"]
    assert extra["pane_id"] is None
    assert extra["fix_report_written"] is False
    (fid,) = extra["dispatched_ids"]
    # The ledger is written before the dispatch, so the finding is spent an attempt and
    # stays queued for the next cycle.
    ledger = load_ledger(ledger_path(AUDIT_JOB))
    assert ledger is not None
    assert ledger.entries[fid].attempts == 1
    assert ledger.entries[fid].queued
    assert [a.name for a in client.agents] == [AUDIT_AGENT]


@pytest.mark.parametrize(
    ("client_factory", "reason", "final_status"),
    [
        pytest.param(
            lambda: _FixNotReady(_auditor([_finding(1)])),
            "agent_not_interactive",
            None,
            id="never_interactive",
        ),
        pytest.param(
            lambda: _FakeHerdr(_auditor([_finding(1)], fix_status="blocked")),
            "agent_prompt_failed",
            "blocked",
            id="settles_blocked",
        ),
    ],
)
def test_audit_fix_worker_that_does_not_settle_keeps_its_findings_queued(
    audit_repo: Path,
    history: Path,
    fast_waits: None,
    client_factory: Callable[[], _FakeHerdr],
    reason: str,
    final_status: str | None,
) -> None:
    job = _due_audit_job(audit_repo, history, start_timeout_ms=10)
    client = client_factory()

    summary, failed = _run_audit_job(job, history, client)

    assert (summary, failed) == (f"audit-type-health: failed ({reason})", True)
    record, extra = _last_audit(history)
    assert record.state == "failed"
    assert extra["gate"] == "fix_dispatched"
    assert extra["reason"] == reason
    assert extra["agent_name"] == FIX_AGENT
    assert extra["pane_id"] == "w1:p2"
    assert extra["final_agent_status"] == final_status
    assert extra["fix_report_written"] is False
    (fid,) = extra["dispatched_ids"]
    ledger = load_ledger(ledger_path(AUDIT_JOB))
    assert ledger is not None
    assert (ledger.entries[fid].attempts, ledger.entries[fid].queued) == (1, True)
    assert not _worktree(audit_repo, "audit-fix").exists()
    assert client.notifications == ["herdr-routines: audit-type-health failed"]


# -- an audit that meets the model's quota wall (issue 109) ----------------------------

_WALL = "Free usage exceeded"


@pytest.fixture(autouse=True)
def _no_open_pr(monkeypatch: pytest.MonkeyPatch) -> None:
    """A walled fix worker is asked whether its PR is open; no test here may run `gh`."""
    patch_dispatch(monkeypatch, "has_open_pr", lambda _repo, _branch: False)


class _Walled(_FakeHerdr):
    """The agent `walled` runs into the quota wall: the watchdog kills its prompt
    (`status` None), or it ends `status` with the wall on its screen. The audit agent
    otherwise writes its manifest. Only its first `times` prompts hit the wall."""

    def __init__(self, walled: str, status: str | None, *, times: int = 99) -> None:
        super().__init__(self._settle)
        self._walled = walled
        self._status = status
        self._times = times
        self._on_wall = False
        self.bodies: list[str | None] = []

    def notification_show(
        self, title: str, *, body: str | None = None, sound: str = "none"
    ) -> None:
        self.bodies.append(body)

    def _settle(self, agent: Any) -> str:
        self._on_wall = agent.name == self._walled and self._times > 0
        if not self._on_wall:
            return _auditor([_finding(1)])(agent)
        self._times -= 1
        if self._status is None:
            raise PromptWatchdogKilled(
                "failure marker matched", marker=_WALL, screen_text=_WALL
            )
        return self._status

    def agent_read_visible(self, target: str, *, lines: int = 200) -> str:
        return _WALL if self._on_wall else ""


def _tick_audit(job: Job, history: Path, client: _FakeHerdr) -> None:
    tick.run_tick(
        RoutinesConfig(jobs=(job,)),
        history,
        client=client,  # type: ignore[arg-type]
        now=NOW,
    )


@pytest.mark.parametrize(
    "status",
    [
        pytest.param(None, id="killed"),
        pytest.param("blocked", id="blocked"),
        pytest.param("idle", id="settled"),
    ],
)
@pytest.mark.parametrize(
    ("walled", "phase"),
    [
        pytest.param(AUDIT_AGENT, "audit", id="audit_agent"),
        pytest.param(FIX_AGENT, None, id="fix_worker"),
    ],
)
def test_audit_agent_stopped_by_the_quota_wall_is_recorded_as_quota_exhausted(
    audit_repo: Path,
    history: Path,
    walled: str,
    phase: str | None,
    status: str | None,
) -> None:
    job = _due_audit_job(audit_repo, history)
    client = _Walled(walled, status)

    _tick_audit(job, history, client)

    record, extra = _last_audit(history)
    assert record.state == "failed"
    assert extra["reason"] == "quota_exhausted"
    assert _WALL in extra["error"]
    assert extra.get("phase") == phase
    tail = f"{AUDIT_RUN_ID}-{'audit' if walled == AUDIT_AGENT else 'fix'}.tail.txt"
    assert _WALL in (default_reports_dir() / tail).read_text()
    if walled == FIX_AGENT:
        (fid,) = extra["dispatched_ids"]
        ledger = load_ledger(ledger_path(AUDIT_JOB))
        assert ledger is not None
        # An outage is not an attempt (issue 105), so walls never suppress a finding.
        assert (ledger.entries[fid].attempts, ledger.entries[fid].queued) == (0, True)
    else:
        assert [a.name for a in client.agents] == [AUDIT_AGENT]


def test_audit_that_wrote_its_manifest_passes_with_the_wall_on_its_screen(
    audit_repo: Path, history: Path
) -> None:
    job = _due_audit_job(audit_repo, history)

    class _WallOnScreen(_FakeHerdr):
        def agent_read_visible(self, target: str, *, lines: int = 200) -> str:
            return _WALL if target == AUDIT_AGENT else ""

    client = _WallOnScreen(_auditor([]))

    _tick_audit(job, history, client)

    record, extra = _last_audit(history)
    assert (record.state, extra["gate"]) == ("done", "passed")


def _two_model_audit(repo: Path, history: Path) -> Job:
    return replace(
        _due_audit_job(repo, history),
        agent_kind="opencode",
        model="vendor/first",
        fallback_model="vendor/second",
    )


@pytest.mark.parametrize(
    "status",
    [pytest.param(None, id="killed"), pytest.param("idle", id="settled")],
)
@pytest.mark.parametrize("walled", [AUDIT_AGENT, FIX_AGENT], ids=["audit", "fix"])
def test_a_walled_audit_agent_is_followed_by_one_on_the_fallback_model(
    audit_repo: Path, history: Path, walled: str, status: str | None
) -> None:
    job = _two_model_audit(audit_repo, history)
    client = _Walled(walled, status, times=1)

    _tick_audit(job, history, client)

    record, extra = _last_audit(history)
    assert (record.state, extra["gate"]) == ("done", "fix_dispatched")
    # The row names the fix worker, so `fallback_model` is about that agent alone.
    who, key, other = (
        ("audit agent", "audit_fallback_model", "fallback_model")
        if walled == AUDIT_AGENT
        else ("fix worker", "fallback_model", "audit_fallback_model")
    )
    assert extra[key] == "vendor/second"
    assert other not in extra
    assert client.bodies == [
        f"fix worker ran for 1 findings; {who} via fallback_model=vendor/second"
    ]
    assert [a.name for a in client.agents].count(walled) == 2


@pytest.mark.parametrize("walled", [AUDIT_AGENT, FIX_AGENT], ids=["audit", "fix"])
def test_two_walled_audit_agents_give_one_quota_row(
    audit_repo: Path, history: Path, walled: str
) -> None:
    job = _two_model_audit(audit_repo, history)
    client = _Walled(walled, None)

    _tick_audit(job, history, client)

    record, extra = _last_audit(history)
    assert (record.state, extra["reason"]) == ("failed", "quota_exhausted")
    assert extra["fallback_model"] == "vendor/second"
    assert [a.name for a in client.agents].count(walled) == 2


@pytest.mark.parametrize("name_length", [21, 22, 23, 24])
def test_a_reboot_closes_the_gate_worker_of_a_long_named_job(
    tmp_path: Path, history: Path, monkeypatch: pytest.MonkeyPatch, name_length: int
) -> None:
    """The 32-character cap left no hash in the name of a 23 or 24 character job's gate
    worker, so the tick did not take the agent for the job's own after a reboot."""
    name = "a" * name_length
    job = make_job(
        tmp_path,
        name=name,
        kind="gated",
        target="base",
        checks=(GateCheck(kind="command", command="true"),),
        workspace="worktree",
        cron="0 0 1 1 *",
    )
    run_id = f"{name}-20261001T070000Z"
    _seed(
        history, job, running_age_ms=job.timeout_ms + STALE_MARGIN_MS * 2, run_id=run_id
    )
    patch_dispatch(monkeypatch, "system_boot_epoch", lambda: NOW.timestamp())
    worker = build_gate_worker_agent_name(name, run_id)
    client = GuardClient(panes={worker: ("blocked", "w3:p1")})

    _tick_audit(job, history, client)  # type: ignore[arg-type]

    assert client.closed == ["w3:p1"]
    assert worker != build_gate_worker_agent_name(name, f"{name}-20261008T070000Z")


def test_a_fallback_audit_that_writes_no_manifest_still_names_its_model(
    audit_repo: Path, history: Path
) -> None:
    job = _two_model_audit(audit_repo, history)

    class _SecondWritesNothing(_Walled):
        def _settle(self, agent: Any) -> str:
            if self._times:
                return super()._settle(agent)
            self._on_wall = False
            return "idle"

    client = _SecondWritesNothing(AUDIT_AGENT, None, times=1)

    _tick_audit(job, history, client)

    record, extra = _last_audit(history)
    assert (record.state, extra["reason"]) == ("failed", "findings_manifest_invalid")
    assert extra["fallback_model"] == "vendor/second"


@pytest.mark.parametrize(
    ("with_fallback", "open_from", "agents"),
    [(False, 1, 1), (True, 1, 1), (True, 2, 2)],
    ids=["no_fallback", "first_agent_opened_it", "second_agent_opened_it"],
)
@pytest.mark.parametrize("status", ["idle", None], ids=["finished", "killed"])
def test_a_walled_audit_fix_worker_whose_pr_is_open_has_done_its_work(
    audit_repo: Path,
    history: Path,
    monkeypatch: pytest.MonkeyPatch,
    with_fallback: bool,
    open_from: int,
    agents: int,
    status: str | None,
) -> None:
    """Its findings are handed off: left queued, the next cycle would open a second PR.
    `open_from` is the first time of asking at which the branch has an open PR."""
    job = (
        _two_model_audit(audit_repo, history)
        if with_fallback
        else _due_audit_job(audit_repo, history, agent_kind="opencode")
    )
    asked: list[str] = []

    def has_open_pr(_repo: Path, branch: str) -> bool:
        asked.append(branch)
        return len(asked) >= open_from

    patch_dispatch(monkeypatch, "has_open_pr", has_open_pr)
    client = _Walled(FIX_AGENT, status)

    _tick_audit(job, history, client)

    record, extra = _last_audit(history)
    assert (record.state, extra.get("reason")) == ("done", None)
    assert extra.get("error") is None
    assert [a.name for a in client.agents].count(FIX_AGENT) == agents
    assert ("fallback_model" in extra) == (agents == 2)
    assert set(asked) == {runner.build_branch_name(AUDIT_JOB, AUDIT_RUN_ID)}
    (fid,) = extra["dispatched_ids"]
    ledger = load_ledger(ledger_path(AUDIT_JOB))
    assert ledger is not None
    assert not ledger.entries[fid].queued


def test_the_wall_stands_when_github_cannot_say_whether_a_pr_is_open(
    audit_repo: Path, history: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    job = _due_audit_job(audit_repo, history, agent_kind="opencode")

    def unreadable(_repo: Path, _branch: str) -> bool:
        raise GitHubError("gh pr list failed")

    patch_dispatch(monkeypatch, "has_open_pr", unreadable)

    _tick_audit(job, history, _Walled(FIX_AGENT, "idle"))

    record, extra = _last_audit(history)
    assert (record.state, extra["reason"]) == ("failed", "quota_exhausted")


@pytest.mark.parametrize("with_fallback", [False, True])
def test_a_walled_audit_agent_that_wrote_its_manifest_has_done_its_work(
    audit_repo: Path, history: Path, with_fallback: bool
) -> None:
    job = (
        _two_model_audit(audit_repo, history)
        if with_fallback
        else _due_audit_job(audit_repo, history, agent_kind="opencode")
    )

    class _WroteThenWalled(_Walled):
        def _settle(self, agent: Any) -> str:
            if agent.name == AUDIT_AGENT:
                _auditor([_finding(1)])(agent)
            return super()._settle(agent)

    client = _WroteThenWalled(AUDIT_AGENT, None)

    _tick_audit(job, history, client)

    record, extra = _last_audit(history)
    assert (record.state, extra["gate"]) == ("done", "fix_dispatched")
    assert [a.name for a in client.agents] == [AUDIT_AGENT, FIX_AGENT]


def test_the_fix_pr_is_looked_for_once_for_each_agent(
    audit_repo: Path, history: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A second read could fail and take back what the first one proved."""
    job = _two_model_audit(audit_repo, history)
    asked: list[str] = []

    def answers_once(_repo: Path, branch: str) -> bool:
        asked.append(branch)
        if len(asked) > 1:
            raise GitHubError("gh pr list failed")
        return True

    patch_dispatch(monkeypatch, "has_open_pr", answers_once)

    _tick_audit(job, history, _Walled(FIX_AGENT, None))

    record, _extra = _last_audit(history)
    assert (record.state, len(asked)) == ("done", 1)


# -- a review target that keeps hitting the quota wall (issue 117) ----------------------


def _tick_reviews(env: ReviewEnv, *, minutes: int) -> None:
    tick.run_tick(
        RoutinesConfig(jobs=(env.job,)),
        env.history,
        client=env.client,  # type: ignore[arg-type]
        now=NOW + timedelta(minutes=minutes),
    )


def _wall() -> PromptWatchdogKilled:
    return PromptWatchdogKilled(
        "failure marker matched",
        marker="Free usage exceeded",
        screen_text="Error: Free usage exceeded",
    )


def test_one_five_hour_quota_window_never_puts_a_review_off_by_a_day(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A review job has no wait after a wall, so its cron alone sets how many it meets."""
    walled = {"now": True}

    def on_prompt(text: str) -> None:
        if walled["now"]:
            raise _wall()
        _mark_posted(env.gh)(text)

    env = _review_env(
        tmp_path,
        monkeypatch,
        prs=(_pr(1),),
        client=lambda _gh: ReviewHerdrClient(on_prompt=on_prompt),
        cron="*/20 * * * *",
    )
    for minutes in range(0, 301, 20):
        _tick_reviews(env, minutes=minutes)
    assert len(env.client.started) == 16

    walled["now"] = False
    _tick_reviews(env, minutes=320)

    assert len(env.client.started) == 17
    assert env.target_records()[-1].state == "done"


def test_a_review_target_that_always_matches_is_tried_once_a_day_after_eight_walls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def on_prompt(text: str) -> None:
        if "acme/widgets#1" in text:
            raise _wall()
        _mark_posted(env.gh)(text)

    env = _review_env(
        tmp_path,
        monkeypatch,
        prs=(_pr(1),),
        client=lambda _gh: ReviewHerdrClient(on_prompt=on_prompt),
        max_workers_per_tick=1,
        cron="0 * * * *",
    )
    for hour in range(8):
        _tick_reviews(env, minutes=60 * hour)
    # A new target whose own wall is later than the waiting one's, so it sorts behind it.
    env.gh.search = ReviewSearch(
        prs=(_pr(1), _pr(2, created_at="2026-10-02T00:00:00Z"))
    )
    append(
        env.history,
        HistoryRecord(
            ts=NOW + timedelta(hours=7, minutes=30),
            job=env.job.name,
            state="failed",
            run_id="earlier",
            extra={"target_key": "acme/widgets#2", "reason": "quota_exhausted"},
        ),
    )

    _tick_reviews(env, minutes=60 * 8)

    second = env.target_records()[-1]
    assert second.extra is not None
    assert (second.state, second.extra["target_key"]) == ("done", "acme/widgets#2")
    report = (default_reports_dir() / f"review-{env.run_id()}.md").read_text()
    assert "- acme/widgets#1: quota_wait" in report
    assert "- **Failed**: 0" in report

    for hour in range(13, 8 + 2 * 24, 6):
        _tick_reviews(env, minutes=60 * hour)
    tried_at = [
        (r.ts - NOW) // timedelta(hours=1)
        for r in env.target_records()
        if r.extra and r.extra["target_key"] == "acme/widgets#1"
    ]
    assert tried_at == [*range(8), 31, 55]


@pytest.mark.parametrize("trigger", ["request", "manual"])
def test_a_run_a_person_asked_for_tries_a_waiting_review_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, trigger: str
) -> None:
    def on_prompt(_text: str) -> None:
        raise _wall()

    env = _review_env(
        tmp_path,
        monkeypatch,
        prs=(_pr(1),),
        client=lambda _gh: ReviewHerdrClient(on_prompt=on_prompt),
        cron="0 * * * *",
    )
    for hour in range(9):
        _tick_reviews(env, minutes=60 * hour)
    assert len(env.client.started) == 8

    at = NOW + timedelta(hours=8, minutes=5)
    tick.dispatch_manual_occurrence(
        env.job,
        env.history,
        dispatch_common.Occurrence(
            runner.make_run_id(env.job.name, at), HistoryExtra(trigger=trigger)
        ),
        client=env.client,  # type: ignore[arg-type]
        now=at,
    )

    assert len(env.client.started) == 9


# -- issue 121: a failed launch does not start a review target's count of walls again -----


def test_a_review_that_meets_walls_and_failed_launches_in_turn_is_tried_once_a_day(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class OtherLaunchFails(ReviewHerdrClient):
        def agent_start(self, **kwargs: Any) -> None:
            super().agent_start(**kwargs)
            if len(self.started) % 2 == 0:
                raise HerdrCliError("timed out waiting for agent startup", exit_code=1)

    def on_prompt(_text: str) -> None:
        raise _wall()

    env = _review_env(
        tmp_path,
        monkeypatch,
        prs=(_pr(1),),
        client=lambda _gh: OtherLaunchFails(on_prompt=on_prompt),
        cron="0 * * * *",
    )
    launched_at: list[int] = []
    for hour in range(48):
        before = len(env.client.started)
        _tick_reviews(env, minutes=60 * hour)
        if len(env.client.started) > before:
            launched_at.append(hour)

    # Walls at the even hours, the 8th at hour 14. A day later the launch fails, so it is
    # tried again an hour after, and that wall starts the next wait.
    assert launched_at == [*range(15), 38, 39]


def test_a_review_that_never_starts_does_not_hold_back_one_with_a_day_old_wall(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class SecondNeverStarts(ReviewHerdrClient):
        def agent_start(self, **kwargs: Any) -> None:
            super().agent_start(**kwargs)
            second = build_review_agent_prefix(env.job.name, "acme/widgets#2")
            if kwargs["name"].startswith(second):
                raise HerdrCliError("timed out waiting for agent startup", exit_code=1)

    two = (_pr(1), _pr(2, created_at="2026-10-02T00:00:00Z"))
    env = _review_env(
        tmp_path,
        monkeypatch,
        prs=two,
        client=lambda gh: SecondNeverStarts(on_prompt=_mark_posted(gh)),
        max_workers_per_tick=1,
        cron="0 * * * *",
    )
    append(
        env.history,
        HistoryRecord(
            ts=NOW - timedelta(hours=25),
            job=env.job.name,
            state="failed",
            run_id="earlier",
            extra={"target_key": "acme/widgets#1", "reason": "quota_exhausted"},
        ),
    )

    _tick_reviews(env, minutes=0)
    # A newer one without any trouble: the failed launch let the old wall be forgotten, so
    # the first target is back in its place before it.
    third = _pr(3, created_at="2026-10-03T00:00:00Z")
    env.gh.search = ReviewSearch(prs=(*two, third))
    _tick_reviews(env, minutes=60)

    assert [
        (r.state, r.extra["target_key"])
        for r in env.target_records()[1:]
        if r.extra is not None
    ] == [("failed", "acme/widgets#2"), ("done", "acme/widgets#1")]


def test_a_review_whose_launch_failed_once_gets_its_place_back_after_a_day(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class FirstLaunchFails(ReviewHerdrClient):
        def agent_start(self, **kwargs: Any) -> None:
            super().agent_start(**kwargs)
            if len(self.started) == 1:
                raise HerdrCliError("timed out waiting for agent startup", exit_code=1)

    first = _pr(1)
    env = _review_env(
        tmp_path,
        monkeypatch,
        prs=(first,),
        client=lambda gh: FirstLaunchFails(on_prompt=_mark_posted(gh)),
        max_targets_per_run=1,
        cron="0 * * * *",
    )
    _tick_reviews(env, minutes=0)
    # On every later run a newer request, without trouble, takes the only slot.
    for hour in range(1, 27):
        newer = _pr(1 + hour, created_at="2026-10-02T00:00:00Z")
        env.gh.search = ReviewSearch(prs=(first, newer))
        _tick_reviews(env, minutes=60 * hour)

    rows = [
        ((r.ts - NOW) // timedelta(hours=1), r.state)
        for r in env.target_records()
        if r.extra is not None and r.extra["target_key"] == "acme/widgets#1"
    ]
    assert rows == [(0, "failed"), (25, "done")]
    assert len(env.client.started) == 27


def test_two_reviews_that_never_start_do_not_starve_a_healthy_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One run a day, so each failed launch is old by the time the other one fails."""

    class OnlyThirdStarts(ReviewHerdrClient):
        def agent_start(self, **kwargs: Any) -> None:
            super().agent_start(**kwargs)
            third = build_review_agent_prefix(env.job.name, "acme/widgets#3")
            if not kwargs["name"].startswith(third):
                raise HerdrCliError("timed out waiting for agent startup", exit_code=1)

    env = _review_env(
        tmp_path,
        monkeypatch,
        prs=tuple(_pr(n, created_at=f"2026-10-0{n}T00:00:00Z") for n in (1, 2, 3)),
        client=lambda gh: OnlyThirdStarts(on_prompt=_mark_posted(gh)),
        max_targets_per_run=1,
        cron=f"{NOW.minute} {NOW.hour} * * *",
    )

    for day in range(3):
        _tick_reviews(env, minutes=24 * 60 * day)

    assert [
        (r.state, r.extra["target_key"])
        for r in env.target_records()
        if r.extra is not None
    ] == [
        ("failed", "acme/widgets#1"),
        ("failed", "acme/widgets#2"),
        ("done", "acme/widgets#3"),
    ]


# -- issue 128: a review that is killed with the tick uses up an attempt ----------------


class _TickKilled(BaseException):
    """The tick's process dies: no `except Exception` runs, and its locks are released."""


def _killing_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    kills: set[int],
    fails: frozenset[int] = frozenset(),
    numbers: tuple[int, ...] = (1,),
    **job_over: Any,
) -> ReviewEnv:
    """The worker of a PR in `kills` gets the tick killed, one of a PR in `fails` writes
    nothing, and any other posts its review."""
    # The fake client lists no agents to reap after a reboot.
    patch_dispatch(monkeypatch, "system_boot_epoch", lambda: None)

    def on_prompt(text: str) -> None:
        if any(f"acme/widgets#{n}" in text for n in kills):
            raise _TickKilled
        if not any(f"acme/widgets#{n}" in text for n in fails):
            _mark_posted(env.gh)(text)

    env = _review_env(
        tmp_path,
        monkeypatch,
        prs=tuple(_pr(n, created_at=f"2026-10-0{n}T00:00:00Z") for n in numbers),
        client=lambda _gh: ReviewHerdrClient(on_prompt=on_prompt),
        **{"cron": "0 * * * *", "notify_policy": "on-failure", **job_over},
    )
    return env


def _survive(env: ReviewEnv, *hours: int) -> None:
    """The timer goes on after a killed tick. The next one only closes the stale run."""
    for hour in hours:
        with suppress(_TickKilled):
            _tick_reviews(env, minutes=60 * hour)


def _given_up(env: ReviewEnv) -> list[str]:
    """The targets of the rows that say so."""
    return [
        str(r.extra["target_key"])
        for r in env.target_records()
        if r.extra and r.extra.get("reason") == "max_attempts_exceeded"
    ]


def _given_up_titles(env: ReviewEnv) -> list[str]:
    return [t for t, _, _ in env.client.notifications if t.endswith("given up")]


def _results(env: ReviewEnv) -> list[tuple[object, str, object]]:
    return [
        (r.extra["target_key"], r.state, r.extra["attempt"])
        for r in env.target_records()
        if r.extra
    ]


@pytest.mark.parametrize("budget", [1, 2])
def test_a_review_that_kills_every_tick_is_given_up_and_told_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, budget: int
) -> None:
    env = _killing_env(tmp_path, monkeypatch, kills={1}, max_attempts_per_target=budget)
    _survive(env, *range(2 * budget + 1))
    told = list(env.client.notifications)

    _survive(env, *range(2 * budget + 1, 2 * budget + 5))

    assert len(env.client.started) == budget
    assert _results(env) == [("acme/widgets#1", "skipped", budget)]
    assert _given_up(env) == ["acme/widgets#1"]
    (body,) = (b or "" for t, b, _ in told if t.endswith("given up"))
    assert _given_up_titles(env) == [
        "herdr-routines: review-my-prs review of acme/widgets#1 given up"
    ]
    assert f"attempt {budget} of {budget}" in body
    assert "may already be posted" in body
    assert "raise max_attempts_per_target" in body
    assert env.client.notifications == told


def test_a_kill_costs_only_the_review_whose_worker_was_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    kills = {2}
    env = _killing_env(
        tmp_path, monkeypatch, kills=kills, numbers=(1, 2), max_attempts_per_target=2
    )
    _survive(env, 0)
    assert len(env.client.started) == 2
    kills.clear()

    _survive(env, 1, 2, 3)

    assert _results(env) == [
        ("acme/widgets#1", "done", 0),
        ("acme/widgets#2", "done", 1),
    ]
    assert _given_up_titles(env) == []


def test_a_killed_review_is_told_although_another_one_kills_that_run_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _killing_env(tmp_path, monkeypatch, kills={1, 2}, numbers=(1, 2))
    _survive(env, 0, 1, 2)
    assert len(env.client.started) == 2
    assert _given_up(env) == ["acme/widgets#1"]
    assert len(_given_up_titles(env)) == 1

    _survive(env, 3, 4, 5)

    assert len(env.client.started) == 2
    assert _given_up(env) == ["acme/widgets#1", "acme/widgets#2"]
    assert len(_given_up_titles(env)) == 2


def test_a_review_killed_before_kills_counted_is_told_and_not_started(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The rows on disk from the version before: a killed run, then a failed launch."""
    env = _killing_env(tmp_path, monkeypatch, kills=set())
    target = HistoryExtra(
        target_key="acme/widgets#1", repo="acme/widgets", pr_number=1, target="pr"
    )

    def old(state: Any, run_id: str, hours_ago: int, **extra: Any) -> None:
        append(
            env.history,
            HistoryRecord(
                ts=NOW - timedelta(hours=hours_ago),
                job=env.job.name,
                state=state,
                run_id=run_id,
                extra=extra,
            ),
        )

    old("running", "killed", 5, trigger="cron")
    old("running", "killed", 5, trigger="cron", **target)
    old(
        "interrupted_unknown",
        "killed",
        4,
        trigger="cron",
        reason="stale_running_record",
    )
    old("running", "unlaunched", 3, trigger="cron")
    old("running", "unlaunched", 3, trigger="cron", **target)
    old("failed", "unlaunched", 3, reason="agent_start_failed", attempt=0, **target)
    old("failed", "unlaunched", 3, trigger="cron")

    _survive(env, 0, 1, 2)

    assert env.client.started == []
    assert _given_up(env) == ["acme/widgets#1"]
    assert len(_given_up_titles(env)) == 1


def test_a_review_that_ended_by_itself_is_not_told_as_given_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both are out of attempts. One is posted, and its own run told of the other."""
    env = _killing_env(
        tmp_path, monkeypatch, kills=set(), fails=frozenset({2}), numbers=(1, 2)
    )

    _survive(env, 0, 1, 2)

    assert _results(env) == [
        ("acme/widgets#1", "done", 0),
        ("acme/widgets#2", "failed", 0),
    ]
    assert _given_up_titles(env) == []


def test_no_second_review_starts_beside_one_that_outlived_the_tick(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    kills = {1}
    env = _killing_env(tmp_path, monkeypatch, kills=kills, max_attempts_per_target=2)
    _survive(env, 0)
    env.client.statuses = {env.client.started[0]: "working"}

    _survive(env, 1, 2, 3)
    assert len(env.client.started) == 1

    env.client.statuses = {}
    kills.clear()
    _survive(env, 4)

    assert len(env.client.started) == 2
    assert _results(env) == [
        ("acme/widgets#1", "skipped", 1),
        ("acme/widgets#1", "skipped", 1),
        ("acme/widgets#1", "done", 1),
    ]
