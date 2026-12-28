"""Acceptance tests for issue 014: API / webhook trigger (event-triggered job type).

Maps 1:1 to the `## Acceptance criteria` in
`docs/pipeline/runs/20261013T050000Z/spec.md` (spec v2). Each test is named
exactly as the criterion's `Test:` suffix requires.

The feature does not exist yet: these tests drive the real tick path
(`run_tick` with a fake `GhClient` + recording Herdr client, `load_config`
for schema) and assert the spec-mandated behaviour — poll + diff against
`last_seen_event_ids`, one worker per new event, `event_id` dedup, per-event
retry budget, fail-closed gate errors. They fail until the `github_event`
check kind lands in `config.py` / `auto_fix.py` / `tick.py`.

Contract notes for the implementer (deliberate, from the spec):

- Polling reuses the existing `GhClient` protocol (`pr_list` / `graphql`
  shapes, read-only). The `EventGhClient` fake below serves the single
  canned event on every read seam, so the poll may use any of them.
- The canned event is PR #42 labelled `ready-for-agent`. History keys are
  `last_seen_event_ids` (list), `event_id` (containing `42`), and
  `gate` (`passed` | `failed`). Per-attempt records carry
  `reason: gate_failed` plus `event_id`.
"""

import json
import re
import subprocess as _sp
from collections import defaultdict
from collections.abc import Callable, Sequence
from contextlib import suppress
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

import pytest
import yaml

from herdr_routines import cli
from herdr_routines.auto_fix import (
    GithubEvent,
    build_event_fix_prompt,
    enrich_event_detail,
    event_worktree_slug,
    poll_github_event,
)
from herdr_routines.config import GateCheck, GithubEventMatch, Job, RoutinesConfig
from herdr_routines.config_file import ConfigError
from herdr_routines.dispatch_common import (
    Occurrence,
    _WorkerFailed,
    _WorkerResult,
    _WorkerSettled,
)
from herdr_routines.gated_event_flow import _verify_event_worker
from herdr_routines.github import (
    AuthoredText,
    Issue,
    PullRequest,
    PullRequestDetail,
    ReviewSearch,
)
from herdr_routines.herdr import HerdrCliError, PromptWatchdogKilled
from herdr_routines.history import HistoryExtra, HistoryRecord, append, read_job
from herdr_routines.repos import CheckoutBusy
from herdr_routines.runner import make_run_id
from herdr_routines.tick import dispatch_manual_occurrence, run_tick
from tests.dispatch_modules import patch_dispatch
from tests.fake_github import FakeGitHub, check, feedback, issue, pr
from tests.gh_wire import GhWire, Json, read_wire, wire_check
from tests.test_validate import unit_problems

SPEC_PATH = (
    Path(__file__).resolve().parent.parent
    / "docs"
    / "pipeline"
    / "runs"
    / "20261013T050000Z"
    / "spec.md"
)

EVENT_NUMBER = 42
EVENT_LABEL = "ready-for-agent"
EVENT_TITLE = "Add widget exporter behind ready-for-agent"
EVENT_ID = "evt-pr-42-ready-for-agent"
EVENT_BRANCH = "auto/add-widget-exporter"

READ_CALLS = frozenset(
    {
        "api_user",
        "open_prs",
        "prs_with_failed_ci",
        "open_issues",
        "pull_request",
        "commit_checks",
        "review_feedback",
        "comments",
        "inline_comments",
        "issue_activity",
    }
)


# -- helpers -------------------------------------------------------------------


def _git(*args: str, cwd: Path) -> str:
    proc = _sp.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, f"git {' '.join(args)} failed: {proc.stderr}"
    return proc.stdout


def _init_repo(tmp_path: Path) -> Path:
    """A real git repo with `main` + origin, so branch assertions are meaningful."""
    repo = tmp_path / "repo"
    repo.mkdir(parents=True, exist_ok=True)
    _git("init", "-b", "main", cwd=repo)
    _git("config", "user.email", "test@example.com", cwd=repo)
    _git("config", "user.name", "Test", cwd=repo)
    (repo / "README.md").write_text("hello\n")
    _git("add", "README.md", cwd=repo)
    _git("commit", "-m", "initial", cwd=repo)
    _git("remote", "add", "origin", "git@github.com:test/repo.git", cwd=repo)
    return repo


def _branches(repo: Path) -> str:
    return _git("branch", "--list", cwd=repo)


class MockSubprocess:
    """Tick's subprocess seam: git remote detection succeeds, everything else
    is a no-op success (mirrors tests/test_tick.py)."""

    class Result:
        returncode = 0
        stdout = "git@github.com:test/repo.git"
        stderr = ""

    def run(self, *args: Any, **kwargs: Any) -> Any:
        return MockSubprocess.Result()


def _make_event_job(repo: Path, **overrides: Any) -> Job:
    job = Job(
        name="on-label-pr",
        enabled=True,
        cron="* * * * *",
        repo=repo,
        workspace="worktree",
        base="main",
        agent_kind="claude",
        model=None,
        prompt="",
        timeout_ms=600_000,
        start_timeout_ms=30_000,
        catch_up_minutes=120,
        timezone="UTC",
        on_missed="log",
        checks=(GateCheck(kind="github_event", query="prs:labels"),),
        target="pr",
        max_workers_per_tick=1,
        max_attempts_per_target=3,
        kind="gated",
    )
    if not overrides:
        return job
    return replace(job, **overrides)


def _event_pr(user: str, *, checks: str = "SUCCESS") -> PullRequestDetail:
    return pr(
        EVENT_NUMBER,
        head_ref=EVENT_BRANCH,
        author=user,
        title=EVENT_TITLE,
        labels=(EVENT_LABEL,),
        checks=(check("ci", checks),),
    )


def EventGhClient(
    *,
    user: str = "testuser",
    events: bool = True,
    fail: tuple[str, ...] = (),
) -> FakeGitHub:
    """GitHub with one `ready-for-agent` event: PR #42 to the PR reads and issue #42 to
    the issue search. Pass `events=False` for the clean case, `fail` for the
    auth/rate-limit failure case."""
    listed = [_event_pr(user)] if events else []
    found = [issue(EVENT_NUMBER, author=user, title=EVENT_TITLE, labels=(EVENT_LABEL,))]
    return FakeGitHub(
        login=user,
        prs=listed,
        issues=found if events else [],
        threads=defaultdict(feedback),
        posted=defaultdict(tuple),
        inline=defaultdict(tuple),
        commit_runs=[],
        search=ReviewSearch(prs=(), truncated_modes=()),
        created_pr=1,
        fail=set(fail),
    )


def CiGhClient(*, ci_state: str = "FAILURE") -> FakeGitHub:
    """`EventGhClient` whose event PR has one check with the outcome `ci_state`."""
    gh = EventGhClient()
    gh.prs = [_event_pr(gh.login, checks=ci_state)]
    return gh


class RecordingHerdrClient:
    """Superset fake HerdrClient: records spawns, prompts and notifications so
    tests can assert dispatch counts and prompt seeding. Never reports live
    agents (dedup must come from `event_id`, not the live-agent guard)."""

    def __init__(self) -> None:
        self.tab_creates: list[dict[str, Any]] = []
        self.agent_starts: list[str] = []
        self.prompts: list[str] = []
        self.notifications: list[tuple[str, str | None, str]] = []

    def tab_create(self, *, cwd: Any, label: Any = None) -> str:
        self.tab_creates.append({"cwd": str(cwd), "label": label})
        return f"w1:p{len(self.tab_creates)}"

    def agent_start(
        self,
        *,
        name: str,
        kind: str,
        pane_id: str,
        start_timeout_ms: int,
        model: Any = None,
        session_id: Any = None,
    ) -> None:
        self.agent_starts.append(name)

    def agent_interactive_ready(self, target: str) -> bool:
        return True

    def agent_prompt_wait(self, *, target: str, text: str, timeout_ms: int) -> str:
        self.prompts.append(text)
        return "idle"

    def agent_prompt_wait_with_watchdog(
        self,
        *,
        target: str,
        text: str,
        timeout_ms: int,
        poll_interval_s: float = 30.0,
        on_poll: Any = None,
    ) -> str:
        self.prompts.append(text)
        return "idle"

    def agent_read_visible(self, target: str, *, lines: int = 200) -> str:
        return ""

    def agent_statuses(self) -> dict[str, str]:
        return {}

    def agent_session_id(self, name: str) -> str:
        return "sess-1"

    def pane_close(self, pane_id: str) -> None:
        pass

    def settled_agent_pane(self, name: str) -> Any:
        return None

    def notification_show(
        self, title: str, *, body: str | None = None, sound: str = "none"
    ) -> None:
        self.notifications.append((title, body, sound))


def _register_then_tick(
    job: Job,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    gh_client: FakeGitHub,
    client: RecordingHerdrClient,
    *,
    at: datetime,
) -> tuple[Path, Any]:
    """Register on one tick, run the gated path on the next — the shared shape
    every tick-level test here needs."""
    monkeypatch.setenv("HERDR_PLUGIN_STATE_DIR", str(tmp_path / "state"))
    history_path = tmp_path / "state" / "history.jsonl"
    config = RoutinesConfig(jobs=(job,))
    patch_dispatch(monkeypatch, "RealGhClient", lambda: gh_client)
    patch_dispatch(monkeypatch, "ensure_repo", lambda job: job.repo)
    patch_dispatch(monkeypatch, "subprocess", MockSubprocess())
    # These 014-path tests predate issue 078's settle gates and stub git, so no real
    # worktree exists to verify. The gates have their own tests (`_gated_ticks`).
    patch_dispatch(monkeypatch, "_verify_event_worker", lambda *a, **k: ())

    run_tick(config, history_path, client=client, now=at)  # type: ignore[arg-type]
    outcome = run_tick(
        config,
        history_path,
        client=client,  # type: ignore[arg-type]
        now=at + timedelta(minutes=1),
    )
    return history_path, outcome


def _base_calls(calls: list[str]) -> set[str]:
    return {c.split(":")[0] for c in calls}


# -- AC 1: clean tick ------------------------------------------------------------


def test_github_event_clean_tick_no_dispatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC 1: no new matching event -> no agent and no branch, costing only read-only
    `gh api` polls. The poll runs on every tick, so it writes no row either."""
    repo = _init_repo(tmp_path)
    branches_before = _branches(repo)
    job = _make_event_job(repo)
    gh = EventGhClient(events=False)
    client = RecordingHerdrClient()

    t0 = datetime(2026, 10, 13, 5, 0, 0, tzinfo=UTC)
    history_path, _ = _register_then_tick(job, tmp_path, monkeypatch, gh, client, at=t0)

    assert client.tab_creates == [], "clean tick spawned an agent"
    assert client.agent_starts == []
    assert _branches(repo) == branches_before, "clean tick created a branch"
    assert [r.state for r in read_job(history_path, job.name)] == ["registered"]

    # Only the read-only poll ran — no listener, no tunnel, no writes.
    assert len(gh.calls) >= 1, "clean tick never polled gh"
    assert _base_calls(gh.calls) <= READ_CALLS


# -- AC 2: one new event -> one worker -------------------------------------------


def test_github_event_new_event_dispatches_one_worker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC 2: one new matching event dispatches exactly one worker whose prompt
    is seeded with the event payload, plus a per-attempt record with `event_id`."""
    repo = _init_repo(tmp_path)
    job = _make_event_job(repo)
    gh = EventGhClient(events=True)
    client = RecordingHerdrClient()

    t0 = datetime(2026, 10, 13, 5, 0, 0, tzinfo=UTC)
    history_path, _ = _register_then_tick(job, tmp_path, monkeypatch, gh, client, at=t0)

    assert len(client.tab_creates) == 1, (
        f"expected exactly one worker, got {len(client.tab_creates)}"
    )
    assert len(client.prompts) == 1
    prompt = client.prompts[0]
    assert EVENT_TITLE in prompt, "worker prompt is not seeded with the event payload"
    assert str(EVENT_NUMBER) in prompt

    attempts = [
        r
        for r in read_job(history_path, job.name)
        if r.extra and r.extra.get("fix_worker_agent")
    ]
    assert len(attempts) == 1, f"expected one per-attempt record, got {len(attempts)}"
    event_id = attempts[0].extra.get("event_id") if attempts[0].extra else None
    assert event_id is not None, "attempt record carries no event_id"
    assert str(EVENT_NUMBER) in str(event_id)


_EVENT_RECORD_KEYS = [
    "event_id",
    "event_number",
    "attempt",
    "fix_worker_agent",
    "pane_id",
    "report_path",
    "report_written",
    "final_agent_status",
    "target",
]


@pytest.mark.parametrize(
    ("worker_result", "state", "reason", "extra_values", "trailing_keys"),
    [
        pytest.param(
            _WorkerFailed(reason="agent_start_failed", error="boom", pane_id="p1"),
            "failed",
            "agent_start_failed",
            {
                "pane_id": "p1",
                "report_path": None,
                "report_written": False,
                "final_agent_status": None,
                "error": "boom",
            },
            ["reason", "error"],
            id="failure-with-pane",
        ),
        pytest.param(
            _WorkerFailed(reason="clone_failed", error="nope"),
            "failed",
            "clone_failed",
            {
                "pane_id": None,
                "report_path": None,
                "report_written": False,
                "final_agent_status": None,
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
                final_agent_status="idle",
                session_id="sess-9",
            ),
            "done",
            None,
            {
                "pane_id": "p2",
                "report_path": "/reports/r.md",
                "report_written": True,
                "final_agent_status": "idle",
            },
            ["query", "repo", "match", "polled", "last_seen_event_ids"],
            id="settled",
        ),
    ],
)
def test_github_event_worker_result_history_record(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    worker_result: _WorkerResult,
    state: str,
    reason: str | None,
    extra_values: dict[str, Any],
    trailing_keys: list[str],
) -> None:
    """The per-event history record built from a worker result: exact `extra` key order
    (it is the JSONL column order), the values copied from the worker, a failure's own
    reason preserved (issue 078) and the optional `error` key present only when the
    worker reported one."""
    patch_dispatch(
        monkeypatch, "_dispatch_event_worker", lambda **kwargs: worker_result
    )
    repo = _init_repo(tmp_path)
    job = _make_event_job(repo)
    t0 = datetime(2026, 10, 13, 5, 0, 0, tzinfo=UTC)
    history_path, _ = _register_then_tick(
        job,
        tmp_path,
        monkeypatch,
        EventGhClient(events=True),
        RecordingHerdrClient(),
        at=t0,
    )

    [record] = [
        r
        for r in read_job(history_path, job.name)
        if r.extra and "fix_worker_agent" in r.extra
    ]
    assert record.state == state
    assert record.extra is not None
    assert list(record.extra) == _EVENT_RECORD_KEYS + trailing_keys
    assert record.extra.get("reason") == reason
    assert record.extra["target"] == "pr"
    assert record.extra["attempt"] == 0
    for key, value in extra_values.items():
        assert record.extra[key] == value, key


# -- AC 3: re-poll dedups --------------------------------------------------------


def test_github_event_repoll_dedups_same_event(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC 3: re-polling the same event ID dispatches no second worker and
    records a clean pass via `event_id` dedup against `last_seen_event_ids`."""
    repo = _init_repo(tmp_path)
    job = _make_event_job(repo)
    gh = EventGhClient(events=True)
    client = RecordingHerdrClient()

    monkeypatch.setenv("HERDR_PLUGIN_STATE_DIR", str(tmp_path / "state"))
    history_path = tmp_path / "state" / "history.jsonl"
    config = RoutinesConfig(jobs=(job,))
    patch_dispatch(monkeypatch, "RealGhClient", lambda: gh)
    patch_dispatch(monkeypatch, "ensure_repo", lambda job: job.repo)
    patch_dispatch(monkeypatch, "subprocess", MockSubprocess())
    # Stubbed git means no real worktree; the settle gates are 078's own tests.
    patch_dispatch(monkeypatch, "_verify_event_worker", lambda *a, **k: ())

    t0 = datetime(2026, 10, 13, 5, 0, 0, tzinfo=UTC)
    run_tick(config, history_path, client=client, now=t0)  # type: ignore[arg-type]
    run_tick(
        config,
        history_path,
        client=client,  # type: ignore[arg-type]
        now=t0 + timedelta(minutes=1),
    )
    assert len(client.tab_creates) == 1, "first sight of the event must dispatch once"

    # Same event returned again: no second worker.
    run_tick(
        config,
        history_path,
        client=client,  # type: ignore[arg-type]
        now=t0 + timedelta(minutes=2),
    )
    assert len(client.tab_creates) == 1, "re-poll dispatched a duplicate worker"

    records = read_job(history_path, job.name)
    terminal = records[-1]
    assert terminal.state == "done"
    assert terminal.extra is not None
    assert terminal.extra.get("gate") == "passed"
    seen = terminal.extra.get("last_seen_event_ids")
    assert isinstance(seen, list) and any(str(EVENT_NUMBER) in str(e) for e in seen), (
        "clean re-poll must record the deduped event ID"
    )


# -- AC 4: budget taps out -------------------------------------------------------


def test_github_event_budget_exceeded_skips_with_notify(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC 4: `max_attempts_per_target` exceeded for an `event_id` records
    `skipped` plus a notification, with no further worker dispatch."""
    repo = _init_repo(tmp_path)
    job = _make_event_job(repo)

    monkeypatch.setenv("HERDR_PLUGIN_STATE_DIR", str(tmp_path / "state"))
    history_path = tmp_path / "state" / "history.jsonl"
    config = RoutinesConfig(jobs=(job,))
    t0 = datetime(2026, 10, 13, 5, 0, 0, tzinfo=UTC)
    run_tick(config, history_path, client=RecordingHerdrClient(), now=t0)  # type: ignore[arg-type]

    # Burn the whole per-event retry budget with real attempt records.
    for i in range(job.max_attempts_per_target):
        append(
            history_path,
            HistoryRecord(
                ts=t0 + timedelta(minutes=i + 1),
                job=job.name,
                state="done",
                run_id=f"seed-{i}",
                extra={
                    "event_id": EVENT_ID,
                    "pr_number": EVENT_NUMBER,
                    "reason": "gate_failed",
                    "attempt": i,
                },
            ),
        )

    gh = EventGhClient(events=True)
    client = RecordingHerdrClient()
    patch_dispatch(monkeypatch, "RealGhClient", lambda: gh)
    patch_dispatch(monkeypatch, "ensure_repo", lambda job: job.repo)
    patch_dispatch(monkeypatch, "subprocess", MockSubprocess())
    run_tick(
        config,
        history_path,
        client=client,  # type: ignore[arg-type]
        now=t0 + timedelta(minutes=60),
    )

    assert client.tab_creates == [], "over-budget event dispatched a worker"
    skipped = [r for r in read_job(history_path, job.name) if r.state == "skipped"]
    assert skipped, "over-budget event must record skipped"
    titles = [t.lower() for t, _, _ in client.notifications]
    assert any("skipped" in t for t in titles), (
        f"over-budget event must notify, got: {titles}"
    )


# -- AC 5: api failure fails closed ----------------------------------------------


def test_github_event_api_failure_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC 5: `gh api` auth/rate-limit failure fails closed as a gate error —
    never a silent green pass — surfaced like other gate errors."""
    repo = _init_repo(tmp_path)
    job = _make_event_job(repo)
    gh = EventGhClient(events=True, fail=("open_prs", "open_issues"))
    client = RecordingHerdrClient()

    t0 = datetime(2026, 10, 13, 5, 0, 0, tzinfo=UTC)
    history_path, _ = _register_then_tick(job, tmp_path, monkeypatch, gh, client, at=t0)

    assert len(gh.calls) >= 1, "tick never attempted the event poll"
    records = read_job(history_path, job.name)
    terminal = records[-1]
    assert terminal.state == "failed", (
        f"api failure must fail closed, got {terminal.state} "
        f"(silent green: {terminal.extra})"
    )
    assert terminal.extra is not None
    assert terminal.extra.get("gate") != "passed", "gate must not report passed"
    titles = [t.lower() for t, _, _ in client.notifications]
    assert any("failed" in t or "error" in t for t in titles), (
        f"gate error must be surfaced via notify, got: {titles}"
    )


# -- AC 6: config validation -----------------------------------------------------


def _event_job_yaml(
    *,
    query: str = "prs:labels",
    match: str = '{label: "ready-for-agent"}',
    extra_check: str = "",
) -> str:
    return f"""\
version: 1
jobs:
  - name: on-label-pr
    cron: "*/10 * * * *"
    repo: /repo/test
    kind: gated
    max_workers_per_tick: 1
    max_attempts_per_target: 3
    checks:
      - github_event:
          query: {query}
          repo: owner/repo
          match: {match}
          timeout_ms: 60000
{extra_check}\
"""


def test_github_event_config_validation(
    tmp_config_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC 6: the closed `query` set and `match` shape validate with no network,
    and `github_event` mixed with `pr_health`/`command` in one job is rejected."""
    import socket

    def _blocked(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("config validation must not touch the network")

    monkeypatch.setattr(socket, "socket", _blocked)

    from herdr_routines.config_file import load_config

    def _load(text: str) -> RoutinesConfig:
        tmp_config_path.write_text(text)
        return load_config(tmp_config_path)

    # The spec's sample: closed query, match shape, poll timeout.
    cfg = _load(_event_job_yaml())
    job = cfg.job("on-label-pr")
    assert job is not None
    assert job.kind == "gated"
    assert job.checks is not None and len(job.checks) == 1
    check = job.checks[0]
    assert check.kind == "github_event"
    assert getattr(check, "query", None) == "prs:labels"
    assert getattr(check, "timeout_ms", None) == 60000
    match = getattr(check, "match", None)
    assert match is not None and match.get("label") == "ready-for-agent"

    # The other two closed queries validate too.
    for query in ("issues:opened", "ci:failed"):
        cfg = _load(_event_job_yaml(query=query))
        loaded = cfg.job("on-label-pr")
        assert loaded is not None and loaded.checks is not None
        assert getattr(loaded.checks[0], "query", None) == query

    # Unknown query outside the closed set is rejected.
    with pytest.raises(ConfigError):
        _load(_event_job_yaml(query="prs:merged"))

    # Malformed match is rejected.
    with pytest.raises(ConfigError):
        _load(_event_job_yaml(match="{bogus_key: 1}"))

    # A match value must be a non-empty string: a number or "" could never match.
    for bad in ("{label: 123}", "{label: ''}", "{author: [a]}"):
        with pytest.raises(ConfigError, match="non-empty string"):
            _load(_event_job_yaml(match=bad))

    # An issue has no branch, so `match.branch` with issues:opened can never match.
    with pytest.raises(ConfigError, match="branch"):
        _load(_event_job_yaml(query="issues:opened", match="{branch: main}"))

    # `repo:` must be owner/name, not a bare name the poll cannot split.
    with pytest.raises(ConfigError, match="owner/name"):
        _load(_event_job_yaml().replace("repo: owner/repo", "repo: justaname"))

    # Mixing github_event with pr_health / command in one job is rejected.
    with pytest.raises(ConfigError, match="mix"):
        _load(
            _event_job_yaml(
                extra_check="      - pr_health:\n",
            )
        )
    with pytest.raises(ConfigError, match="mix"):
        _load(
            _event_job_yaml(
                extra_check="      - command: uv run ruff check .\n",
            )
        )


# -- AC 7: history keys, example job, timeout docs --------------------------------


def test_github_event_history_example_and_timeout_docs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC 7: `history.jsonl` carries the new `extra` keys, the shipped
    `deploy/jobs.example.yaml` sample validates, and the cli systemd-timeout
    worst case covers poll time plus workers."""
    from herdr_routines.config_file import ConfigError, load_config
    from herdr_routines.history import HistoryRecord

    # --- history.jsonl round-trips the new extra keys -------------------------
    now = datetime(2026, 10, 13, 5, 0, 0, tzinfo=UTC)
    history_path = tmp_path / "history.jsonl"
    append(
        history_path,
        HistoryRecord(
            ts=now,
            job="on-label-pr",
            state="done",
            run_id="on-label-pr-20261013T050000Z",
            extra={
                "gate": "passed",
                "last_seen_event_ids": [EVENT_ID],
                "event_id": EVENT_ID,
            },
        ),
    )
    records = read_job(history_path, "on-label-pr")
    assert len(records) == 1
    assert records[0].extra is not None
    assert records[0].extra["gate"] == "passed"
    assert records[0].extra["last_seen_event_ids"] == [EVENT_ID]
    assert records[0].extra["event_id"] == EVENT_ID

    # --- the shipped example carries a validating github_event sample ----------
    example = Path(__file__).resolve().parent.parent / "deploy" / "jobs.example.yaml"
    example_text = example.read_text()
    assert "github_event" in example_text, (
        "deploy/jobs.example.yaml must document a github_event job"
    )
    raw = yaml.safe_load(example_text)
    assert isinstance(raw, dict) and isinstance(raw.get("jobs"), list)
    sample_jobs = [
        j
        for j in raw["jobs"]
        if isinstance(j, dict)
        and any(
            isinstance(c, dict) and "github_event" in c for c in (j.get("checks") or [])
        )
    ]
    assert sample_jobs, "example must contain a job with a github_event check"
    sample_path = tmp_path / "sample-jobs.yaml"
    sample_path.write_text(yaml.safe_dump({"version": 1, "jobs": sample_jobs}))
    try:
        sample_cfg = load_config(sample_path)
    except ConfigError as e:
        pytest.fail(f"example github_event job does not validate: {e}")
    sample_job = sample_cfg.job(sample_jobs[0]["name"])
    assert sample_job is not None and sample_job.checks is not None
    assert any(c.kind == "github_event" for c in sample_job.checks)

    # --- systemd-timeout worst case covers poll time plus workers --------------
    def _flagged(job: Job, timeout_s: int) -> bool:
        unit = tmp_path / f"unit-{timeout_s}.service"
        unit.write_text(f"[Service]\nTimeoutStartSec={timeout_s}\n")
        return bool(unit_problems(RoutinesConfig(jobs=(job,)), unit))

    repo = tmp_path / "repo"
    base_job = _make_event_job(repo)
    assert _flagged(base_job, 60), "a 60s unit cannot cover an event job"
    assert not _flagged(base_job, 86_400)

    # Workers covered: some unit size must pass with 1 worker but flag with 3.
    one_worker = _make_event_job(repo, max_workers_per_tick=1)
    three_workers = _make_event_job(repo, max_workers_per_tick=3)
    assert any(
        _flagged(three_workers, t) != _flagged(one_worker, t)
        for t in (300, 600, 1200, 1800, 3600, 7200, 20000)
    ), "systemd worst case must grow with max_workers_per_tick"

    # Poll covered: some unit size must differ when the check timeout grows.
    fast_poll = _make_event_job(
        repo, checks=(GateCheck(kind="github_event", timeout_ms=60_000),)
    )
    slow_poll = _make_event_job(
        repo, checks=(GateCheck(kind="github_event", timeout_ms=600_000),)
    )
    assert any(
        _flagged(slow_poll, t) != _flagged(fast_poll, t)
        for t in (300, 600, 1200, 1800, 3600, 7200, 20000)
    ), "systemd worst case must grow with the event-poll timeout"


# -- Review notes: tiers present -------------------------------------------------


def test_github_event_review_tiers_present() -> None:
    """Review notes: every `## Acceptance criteria` line carries its `Test:`
    name, a `blocking`/`non-blocking` tier, and a `confidence:` rating."""
    text = SPEC_PATH.read_text()
    section = re.split(r"^## Acceptance criteria\s*$", text, flags=re.MULTILINE)[1]
    section = re.split(r"^## \S", section, flags=re.MULTILINE)[0]
    lines = [ln.strip() for ln in section.splitlines() if re.match(r"^\d+\.", ln)]
    assert len(lines) >= 7, f"expected >=7 criteria, got {len(lines)}"
    for line in lines:
        assert "Test: test_github_event_" in line, f"missing test name: {line}"
        assert ("blocking" in line) or ("non-blocking" in line), f"missing tier: {line}"
        assert "confidence:" in line, f"missing confidence: {line}"


# -- Review fixes: issue events, batched ci:failed, slug, prompt -----------------


def test_issue_event_enrichment_skips_pr_view() -> None:
    """`issues:opened` events carry issue numbers, so enrichment must not hit the
    PR-only `pr_view` (which would fail and quietly drop the title)."""
    gh = EventGhClient(events=True)
    check = GateCheck(kind="github_event", query="issues:opened", match={})
    events = poll_github_event(gh, owner="test", repo="repo", check=check)
    assert len(events) == 1
    event = events[0]
    assert event.is_issue is True
    assert event.title == AuthoredText("testuser", EVENT_TITLE)

    before = len(gh.calls)
    detailed = enrich_event_detail(gh, event, owner="test", repo="repo")
    assert detailed is event
    assert not any(c.startswith("pull_request") for c in gh.calls[before:]), (
        "issue enrichment must not call the PR-only pr_view endpoint"
    )


def test_ci_failed_polls_once_without_per_pr_view() -> None:
    """`ci:failed` batches the status rollup into one read instead of a listing and
    one read per PR."""
    gh = CiGhClient(ci_state="FAILURE")
    check = GateCheck(kind="github_event", query="ci:failed", match={})
    events = poll_github_event(gh, owner="owner", repo="repo", check=check)
    assert [e.event_id for e in events] == [f"evt-ci-{EVENT_NUMBER}"]
    assert events[0].title == AuthoredText("testuser", EVENT_TITLE)
    assert gh.calls == ["prs_with_failed_ci"], (
        f"ci:failed must be one batched read, got {gh.calls}"
    )

    # A green rollup yields no events.
    clean = CiGhClient(ci_state="SUCCESS")
    assert poll_github_event(clean, owner="owner", repo="repo", check=check) == []


def test_event_worktree_slug_is_filesystem_safe() -> None:
    """A label with spaces/slashes in the event id must not leak into the worktree
    path, and distinct ids must slug apart."""
    assert event_worktree_slug(EVENT_ID) == EVENT_ID
    dirty = "evt-pr-42-review needed/now"
    slug = event_worktree_slug(dirty)
    assert " " not in slug and "/" not in slug
    assert slug.startswith("evt-pr-42-review-needed-now")
    assert event_worktree_slug("evt-pr-42-a b") != event_worktree_slug("evt-pr-42-a-b")


def test_build_event_fix_prompt_matches_worktree_checkout() -> None:
    """The publish step must reflect the worktree `_dispatch_event_worker` prepared:
    a PR event is on its head branch (no new branch), an issue event gets a PR."""
    pr_event = poll_github_event(
        EventGhClient(events=True),
        owner="test",
        repo="repo",
        check=GateCheck(kind="github_event", query="prs:labels", match={}),
    )[0]
    prompt = build_event_fix_prompt(
        job_name="on-label-pr",
        event=pr_event,
        owner_repo="test/repo",
        report_path="/tmp/report.md",
        base="main",
        title=EVENT_TITLE,
    )
    assert EVENT_BRANCH in prompt
    assert "already checked out" in prompt
    assert "Create a branch" not in prompt

    issue_event = poll_github_event(
        EventGhClient(events=True),
        owner="test",
        repo="repo",
        check=GateCheck(kind="github_event", query="issues:opened", match={}),
    )[0]
    issue_prompt = build_event_fix_prompt(
        job_name="on-label-pr",
        event=issue_event,
        owner_repo="test/repo",
        report_path="/tmp/report.md",
        base="main",
        title=EVENT_TITLE,
    )
    assert "Create a branch" in issue_prompt
    assert "gh pr create --base main" in issue_prompt


def test_github_event_empty_match_validates(tmp_config_path: Path) -> None:
    """An empty `match: {}` is a valid mapping — `ci:failed` jobs may want every
    failing PR without label/branch/author filters."""
    from herdr_routines.config_file import load_config

    tmp_config_path.write_text(_event_job_yaml(match="{}"))
    cfg = load_config(tmp_config_path)
    job = cfg.job("on-label-pr")
    assert job is not None and job.checks is not None
    assert job.checks[0].match == {}


# -- dedup watermark: retry, over-cap and re-fire ----------------------------------


def _labelled(*numbers: int) -> list[PullRequestDetail]:
    return [pr(n, head_ref=f"feature-{n}", labels=(EVENT_LABEL,)) for n in numbers]


def ScriptedEventGh(numbers: list[int]) -> FakeGitHub:
    """`EventGhClient` listing the labelled PRs `numbers`; a test sets `prs` to add,
    keep or clear events between ticks."""
    gh = EventGhClient()
    gh.prs = _labelled(*numbers)
    return gh


class StatusHerdrClient(RecordingHerdrClient):
    """RecordingHerdrClient whose worker settles with the next status from
    `statuses` (then "idle"), to drive a failed worker."""

    def __init__(self, statuses: list[str]) -> None:
        super().__init__()
        self.statuses = statuses

    def agent_prompt_wait_with_watchdog(
        self,
        *,
        target: str,
        text: str,
        timeout_ms: int,
        poll_interval_s: float = 30.0,
        on_poll: Any = None,
    ) -> str:
        self.prompts.append(text)
        return self.statuses.pop(0) if self.statuses else "idle"


def _event_ticks(
    job: Job,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    gh: FakeGitHub,
    client: RecordingHerdrClient,
) -> Any:
    """Register the job, then return a `tick(minute)` callable for later ticks."""
    monkeypatch.setenv("HERDR_PLUGIN_STATE_DIR", str(tmp_path / "state"))
    history_path = tmp_path / "state" / "history.jsonl"
    config = RoutinesConfig(jobs=(job,))
    patch_dispatch(monkeypatch, "RealGhClient", lambda: gh)
    patch_dispatch(monkeypatch, "ensure_repo", lambda job: job.repo)
    patch_dispatch(monkeypatch, "subprocess", MockSubprocess())
    # The 014-path tests below stub git, so no real worktree exists to verify; issue
    # 078's settle gates have their own real-git tests (`_gated_ticks`).
    patch_dispatch(monkeypatch, "_verify_event_worker", lambda *a, **k: ())
    t0 = datetime(2026, 10, 13, 5, 0, 0, tzinfo=UTC)
    run_tick(config, history_path, client=client, now=t0)  # type: ignore[arg-type]

    def tick(minute: int) -> str:
        return run_tick(
            config,
            history_path,
            client=client,  # type: ignore[arg-type]
            now=t0 + timedelta(minutes=minute),
        ).summaries[0]

    return tick


def _dispatched_numbers(client: RecordingHerdrClient) -> list[int]:
    return [int(m.group(1)) for p in client.prompts if (m := re.search(r"#(\d+)", p))]


def test_github_event_over_cap_event_dispatches_on_a_later_tick(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An event left over by `max_workers_per_tick` is not marked seen: the next
    tick dispatches it instead of dropping it forever."""
    repo = _init_repo(tmp_path)
    job = _make_event_job(repo, max_workers_per_tick=1)
    gh = ScriptedEventGh([7, 8])
    client = RecordingHerdrClient()
    tick = _event_ticks(job, tmp_path, monkeypatch, gh, client)

    tick(1)
    tick(2)
    tick(3)
    assert sorted(_dispatched_numbers(client)) == [7, 8]


def test_github_event_failed_worker_retries_until_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed worker leaves its event out of the watermark, so later ticks retry it;
    once the per-event budget is spent it is skipped (with one notify) and seen."""
    repo = _init_repo(tmp_path)
    job = _make_event_job(repo, max_attempts_per_target=2)
    gh = ScriptedEventGh([7])
    client = StatusHerdrClient(["failed", "failed"])
    tick = _event_ticks(job, tmp_path, monkeypatch, gh, client)

    for minute in range(1, 6):
        tick(minute)

    assert _dispatched_numbers(client) == [7, 7], "two attempts, then the budget"
    skipped = [n for n in client.notifications if "skipped" in n[0].lower()]
    assert len(skipped) == 1, "budget exhaustion notifies once, not every tick"


def test_github_event_refires_after_it_clears(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The watermark is the latest poll, not all history: an event that clears and
    comes back (CI red again, a label re-added) dispatches again."""
    repo = _init_repo(tmp_path)
    job = _make_event_job(repo)
    gh = ScriptedEventGh([7])
    client = RecordingHerdrClient()
    tick = _event_ticks(job, tmp_path, monkeypatch, gh, client)

    tick(1)  # fires
    tick(2)  # same event: deduped
    gh.prs = []
    tick(3)  # cleared
    gh.prs = _labelled(7)
    tick(4)  # back: fires again
    assert _dispatched_numbers(client) == [7, 7]


def _issues(*numbers: int) -> list[Issue]:
    return [issue(n, title=f"Issue {n}") for n in numbers]


def ScriptedIssueGh(numbers: list[int]) -> FakeGitHub:
    """`EventGhClient` whose issue search finds `numbers`."""
    gh = EventGhClient()
    gh.issues = _issues(*numbers)
    return gh


def _issue_job(repo: Path) -> Job:
    check = GateCheck(kind="github_event", query="issues:opened", match={})
    return _make_event_job(repo, checks=(check,), max_workers_per_tick=5)


def test_issues_opened_first_poll_adopts_open_issues_as_baseline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Enabling an `issues:opened` job dispatches nothing for the issues already
    open: the first poll records them as seen, and only an issue opened after
    that gets a worker (issue #164)."""
    repo = _init_repo(tmp_path)
    job = _issue_job(repo)
    gh = ScriptedIssueGh([3, 4])
    client = RecordingHerdrClient()
    tick = _event_ticks(job, tmp_path, monkeypatch, gh, client)

    tick(1)
    assert client.tab_creates == [], "first poll dispatched on pre-existing issues"
    history_path = tmp_path / "state" / "history.jsonl"
    terminal = read_job(history_path, job.name)[-1]
    assert terminal.state == "done"
    assert terminal.extra is not None
    assert terminal.extra.get("gate") == "baseline"
    assert terminal.extra.get("last_seen_event_ids") == ["evt-issue-3", "evt-issue-4"]

    gh.issues = _issues(3, 4, 5)
    tick(2)
    assert _dispatched_numbers(client) == [5]


def test_issues_opened_failed_first_poll_does_not_count_as_baseline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed poll records no watermark, so the next successful poll is still the
    first one and adopts the baseline rather than dispatching every open issue."""
    repo = _init_repo(tmp_path)
    job = _issue_job(repo)
    gh = ScriptedIssueGh([3, 4])
    client = RecordingHerdrClient()
    tick = _event_ticks(job, tmp_path, monkeypatch, gh, client)

    gh.fail = {"open_issues"}
    tick(1)
    gh.fail = set()
    tick(2)
    assert client.tab_creates == []


def test_issues_opened_empty_baseline_still_counts_as_polled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A first poll that finds no open issues is a baseline too (an empty one): the
    first issue opened after it is new and dispatches."""
    repo = _init_repo(tmp_path)
    job = _issue_job(repo)
    gh = ScriptedIssueGh([])
    client = RecordingHerdrClient()
    tick = _event_ticks(job, tmp_path, monkeypatch, gh, client)

    tick(1)
    gh.issues = _issues(9)
    tick(2)
    assert _dispatched_numbers(client) == [9]


# -- Same-repo PRs, trusted issue authors, head ref validation --------------------


def _PrPollGh(prs: list[Json]) -> FakeGitHub:
    """`EventGhClient` whose PR reads are what the real adapter makes of the payloads
    `prs`, on both listings (prs:labels and ci:failed)."""
    gh = EventGhClient()
    wire = GhWire(prs=prs, aggregate="FAILURE")

    def open_prs() -> tuple[PullRequest, ...]:
        return read_wire(wire, lambda real: real.open_prs(owner="o", repo="r"))

    def failed_ci() -> tuple[PullRequest, ...]:
        return read_wire(
            wire, lambda real: real.prs_with_failed_ci(owner="o", repo="r")
        )

    def pull_request(*, number: int) -> PullRequestDetail:
        return read_wire(
            wire,
            lambda real: real.pull_request(owner="o", repo="r", number=number),
        )

    gh.on |= {
        "open_prs": open_prs,
        "prs_with_failed_ci": failed_ci,
        "pull_request": pull_request,
    }
    return gh


def _poll_pr(number: int, **fields: object) -> Json:
    payload: Json = {
        "number": number,
        "title": f"PR {number}",
        "headRefName": f"feature-{number}",
        "author": {"login": "testuser"},
        "labels": [{"name": EVENT_LABEL}],
        "statusCheckRollup": [wire_check("ci", "FAILURE")],
    }
    return payload | fields


@pytest.mark.parametrize("query", ["prs:labels", "ci:failed"])
def test_pr_events_only_come_from_same_repo_prs(query: str) -> None:
    """A fork PR's head branch would be checked out in our clone under a name the fork
    chose, so PR events only fire for PRs that say their branch is in this repo. A
    payload that does not say is treated as a fork."""
    gh = _PrPollGh(
        [
            _poll_pr(1, isCrossRepository=False),
            _poll_pr(2, isCrossRepository=True),
            _poll_pr(3),  # field missing
            _poll_pr(4, isCrossRepository=None),
        ]
    )
    check = GateCheck(kind="github_event", query=query, match={})
    events = poll_github_event(gh, owner="o", repo="r", check=check)
    assert [e.number for e in events] == [1]


def _IssueAuthorsGh(
    authors: dict[int, str | None],
    *,
    missing: frozenset[int] = frozenset(),
    fail: tuple[str, ...] = (),
) -> FakeGitHub:
    """An `issues:opened` search whose issue N is authored by `authors[N]` (a login, or
    None for a deleted account); an issue in `missing` has no `author` key at all. The
    real adapter reads them, and `authors` is read again at each poll."""
    gh = EventGhClient(user="owner", fail=fail)

    def open_issues() -> tuple[Issue, ...]:
        nodes: list[Json] = []
        for n, login in authors.items():
            node: Json = {"number": n, "title": f"Issue {n}", "labels": {"nodes": []}}
            if n not in missing:
                node["author"] = None if login is None else {"login": login}
            nodes.append(node)
        wire = GhWire(issues=nodes)
        return read_wire(wire, lambda real: real.open_issues(owner="o", repo="r"))

    gh.on["open_issues"] = open_issues
    return gh


def test_issues_opened_without_author_match_only_fires_for_trusted_authors() -> None:
    """Without `match.author`, only issues from the trusted set fire: the configured
    logins (case-insensitive) plus the gh user. Anyone else, a deleted account and a
    node with no author are all dropped."""
    authors = {1: "owner", 2: "Alice", 3: "stranger", 4: None, 5: "alice"}
    gh = _IssueAuthorsGh(authors, missing=frozenset({5}))
    check = GateCheck(kind="github_event", query="issues:opened", match={})
    events = poll_github_event(
        gh, owner="o", repo="r", check=check, trusted_review_authors=("alice",)
    )
    assert [e.number for e in events] == [1, 2]
    assert "api_user" in gh.calls


def test_issues_opened_explicit_author_match_stays_exact() -> None:
    """An explicit `match.author` keeps its exact-match meaning, trusted or not, and
    needs no gh user lookup."""
    gh = _IssueAuthorsGh({1: "owner", 3: "stranger"})
    check = GateCheck(
        kind="github_event", query="issues:opened", match={"author": "stranger"}
    )
    events = poll_github_event(gh, owner="o", repo="r", check=check)
    assert [e.number for e in events] == [3]
    assert "api_user" not in gh.calls


def test_issues_opened_fails_closed_when_the_gh_user_is_unknown() -> None:
    gh = _IssueAuthorsGh({1: "owner"}, fail=("api_user",))
    check = GateCheck(kind="github_event", query="issues:opened", match={})
    with pytest.raises(RuntimeError):
        poll_github_event(gh, owner="o", repo="r", check=check)


def test_issues_opened_tick_uses_configured_trusted_authors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`run_tick` hands the config's `trusted_review_authors` to the poll."""
    repo = _init_repo(tmp_path)
    job = _issue_job(repo)
    authors: dict[int, str | None] = {}
    gh = _IssueAuthorsGh(authors)
    client = RecordingHerdrClient()
    monkeypatch.setenv("HERDR_PLUGIN_STATE_DIR", str(tmp_path / "state"))
    history_path = tmp_path / "state" / "history.jsonl"
    config = RoutinesConfig(jobs=(job,), trusted_review_authors=("alice",))
    patch_dispatch(monkeypatch, "RealGhClient", lambda: gh)
    patch_dispatch(monkeypatch, "ensure_repo", lambda job: job.repo)
    patch_dispatch(monkeypatch, "subprocess", MockSubprocess())
    t0 = datetime(2026, 10, 13, 5, 0, 0, tzinfo=UTC)

    run_tick(config, history_path, client=client, now=t0)  # type: ignore[arg-type]
    run_tick(  # first poll: empty baseline
        config,
        history_path,
        client=client,  # type: ignore[arg-type]
        now=t0 + timedelta(minutes=1),
    )
    authors |= {7: "alice", 8: "stranger"}
    run_tick(
        config,
        history_path,
        client=client,  # type: ignore[arg-type]
        now=t0 + timedelta(minutes=2),
    )
    assert _dispatched_numbers(client) == [7]


class _RecordingGitSubprocess:
    """Tick's subprocess seam: `git check-ref-format` runs for real, every other call is
    recorded and succeeds like `MockSubprocess`."""

    TimeoutExpired = _sp.TimeoutExpired

    def __init__(self) -> None:
        self.argvs: list[list[str]] = []

    def run(self, argv: list[str], *args: Any, **kwargs: Any) -> Any:
        if argv[:2] == ["git", "check-ref-format"]:
            return _sp.run(
                argv, capture_output=True, text=True, timeout=10, check=False
            )
        self.argvs.append(list(argv))
        return MockSubprocess.Result()

    def worktree_adds(self) -> list[list[str]]:
        return [a for a in self.argvs if "worktree" in a and "add" in a]


@pytest.mark.parametrize("head_ref", ["-b", "bad..ref", "@{-1}", "has space"])
def test_invalid_head_ref_is_skipped_without_a_worktree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, head_ref: str
) -> None:
    """A head ref git would not accept as a branch name never reaches `git worktree
    add`: the event is recorded as skipped (`invalid_head_ref`), marked seen, and not
    retried on the next tick."""
    repo = _init_repo(tmp_path)
    job = _make_event_job(repo)
    gh = _PrPollGh([_poll_pr(7, headRefName=head_ref, isCrossRepository=False)])
    client = RecordingHerdrClient()
    tick = _event_ticks(job, tmp_path, monkeypatch, gh, client)
    git = _RecordingGitSubprocess()
    patch_dispatch(monkeypatch, "subprocess", git)

    tick(1)
    tick(2)

    assert git.worktree_adds() == []
    assert client.tab_creates == []
    history_path = tmp_path / "state" / "history.jsonl"
    skipped = [
        r
        for r in read_job(history_path, job.name)
        if r.extra and r.extra.get("reason") == "invalid_head_ref"
    ]
    assert len(skipped) == 1, "an invalid ref is skipped once, then seen"
    assert skipped[0].state == "skipped"
    assert skipped[0].extra is not None
    assert skipped[0].extra.get("event_id") == f"evt-pr-7-{EVENT_LABEL}"


def test_valid_head_ref_dispatches_with_option_terminator(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A well-formed head ref still dispatches, and `--` ends git's options before the
    worktree path and the ref."""
    repo = _init_repo(tmp_path)
    job = _make_event_job(repo)
    gh = _PrPollGh([_poll_pr(7, headRefName="feature/ok-7", isCrossRepository=False)])
    client = RecordingHerdrClient()
    tick = _event_ticks(job, tmp_path, monkeypatch, gh, client)
    git = _RecordingGitSubprocess()
    patch_dispatch(monkeypatch, "subprocess", git)

    tick(1)

    assert len(client.tab_creates) == 1
    (add,) = git.worktree_adds()
    assert add[-3:-2] == ["--"]
    assert add[-1] == "feature/ok-7"


def test_head_ref_check_that_cannot_run_is_a_retried_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When the branch-name check itself cannot run, the event is neither dispatched nor
    written off as invalid: it is a failed launch, retried after a wait, and costs
    none of the event's attempts (issue 121)."""
    repo = _init_repo(tmp_path)
    job = _make_event_job(repo, max_attempts_per_target=2)
    gh = _PrPollGh([_poll_pr(7, isCrossRepository=False)])
    client = RecordingHerdrClient()
    tick = _event_ticks(job, tmp_path, monkeypatch, gh, client)

    class _NoGit(_RecordingGitSubprocess):
        def run(self, argv: list[str], *args: Any, **kwargs: Any) -> Any:
            if argv[:2] == ["git", "check-ref-format"]:
                raise OSError("git: not found")
            return super().run(argv, *args, **kwargs)

    git = _NoGit()
    patch_dispatch(monkeypatch, "subprocess", git)

    for minute in (1, 2, 56, 111):
        tick(minute)

    assert git.worktree_adds() == []
    assert client.tab_creates == []
    history_path = tmp_path / "state" / "history.jsonl"
    reasons = [
        r.extra.get("reason") for r in read_job(history_path, job.name) if r.extra
    ]
    assert reasons.count("head_ref_check_failed") == 3, "retried after each wait"
    assert "invalid_head_ref" not in reasons
    assert "max_attempts_exceeded" not in reasons


# -- issue 070 AC 2: a dirty retained worktree is refused, not retried into the budget ----


def test_event_worktree_reuse_not_clean_does_not_consume_attempt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The event path shares the reuse refusal with the pr path: no agent ran, so it is a
    `skipped` that spends no attempt (the budget here is 3, the polls 4) and leaves the
    event unseen for the next poll. It is recorded and told to a human once."""
    from herdr_routines.auto_fix import attempt_count_for_event

    repo = _init_repo(tmp_path)
    _git("branch", EVENT_BRANCH, cwd=repo)
    retained = tmp_path / "retained-worktree"
    _git("worktree", "add", str(retained), EVENT_BRANCH, cwd=repo)
    (retained / "leftover.txt").write_text("edited, never committed\n")

    job = _make_event_job(repo)
    gh = EventGhClient(events=True)
    client = RecordingHerdrClient()
    monkeypatch.setenv("HERDR_PLUGIN_STATE_DIR", str(tmp_path / "state"))
    history_path = tmp_path / "state" / "history.jsonl"
    config = RoutinesConfig(jobs=(job,))
    patch_dispatch(monkeypatch, "RealGhClient", lambda: gh)
    patch_dispatch(monkeypatch, "ensure_repo", lambda job: job.repo)

    t0 = datetime(2026, 10, 13, 5, 0, 0, tzinfo=UTC)
    run_tick(config, history_path, client=client, now=t0)  # type: ignore[arg-type]
    for i in range(1, 5):
        run_tick(config, history_path, client=client, now=t0 + timedelta(minutes=i))  # type: ignore[arg-type]

    [registered, refusal] = read_job(history_path, job.name)
    assert registered.state == "registered"
    assert refusal.state == "skipped"
    assert refusal.extra is not None
    assert refusal.extra["reason"] == "worktree_reuse_not_clean"
    assert refusal.extra["event_id"] == EVENT_ID
    assert refusal.extra["worktree_path"] == str(retained)
    assert client.prompts == []
    assert attempt_count_for_event(history_path, job.name, EVENT_ID) == 0
    blocked = [n for n in client.notifications if "blocked" in n[0]]
    assert len(blocked) == 1
    assert str(retained) in (blocked[0][1] or "")


def _refusals(history_path: Path, job: Job) -> list[str]:
    return [
        str(_extra(r)["event_id"])
        for r in read_job(history_path, job.name)
        if _extra(r).get("reason") == "worktree_reuse_not_clean"
    ]


def _dirty_event_worktree(tmp_path: Path) -> tuple[Path, Path]:
    """A repo and its worktree of the event's branch, with an uncommitted file."""
    repo = _init_repo(tmp_path)
    _git("branch", EVENT_BRANCH, cwd=repo)
    worktree = repo / ".worktrees" / "retained"
    _git("worktree", "add", str(worktree), EVENT_BRANCH, cwd=repo)
    (worktree / "leftover.txt").write_text("edited, never committed\n")
    return repo, worktree


def test_a_worktree_that_goes_dirty_again_is_reported_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, worktree = _dirty_event_worktree(tmp_path)
    job = _make_event_job(repo)
    client = _DirtyWorktreeClient(repo, fails=True)
    history_path, tick = _gated_ticks(
        job, tmp_path, monkeypatch, _HeadShaGh(["sha-before"]), client
    )
    tick(1)
    assert _refusals(history_path, job) == [EVENT_ID]

    (worktree / "leftover.txt").unlink()
    tick(2)
    [attempt] = _gate_attempt_records(history_path, job.name)
    assert _extra(attempt)["reason"] == "agent_prompt_failed"
    for minute in (3, 4):
        tick(minute)

    # The attempt's own row and message report the tree, so no refusal row follows it.
    assert _refusals(history_path, job) == [EVENT_ID]
    assert len([n for n in client.notifications if "blocked" in n[0]]) == 2


def test_each_event_on_a_dirty_worktree_is_reported_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, _worktree = _dirty_event_worktree(tmp_path)
    job = _make_event_job(repo)
    # PR #42 with a label that changes: each one is a new event on the same branch.
    gh = EventGhClient()
    client = RecordingHerdrClient()
    history_path, tick = _gated_ticks(job, tmp_path, monkeypatch, gh, client)

    for minute in (1, 2):
        tick(minute)
    assert gh.prs is not None
    gh.prs = [replace(p, labels=("needs-docs",)) for p in gh.prs]
    for minute in (3, 4):
        tick(minute)

    assert _refusals(history_path, job) == [
        f"evt-pr-{EVENT_NUMBER}-{EVENT_LABEL}",
        f"evt-pr-{EVENT_NUMBER}-needs-docs",
    ]
    assert client.prompts == []


# -- issue 078: verified gates for event-target fix workers ----------------------
#
# Maps 1:1 to the `## Acceptance criteria` in
# `docs/pipeline/runs/20261103T050000Z/spec.md` (spec v2). `done` is the agent's
# word here too: a settled event worker must prove its query's required action
# (push/reply for a PR event, a comment or linked PR for an issue event) before it
# stays `done`, and a failure keeps its own reason. Worktrees are real git trees
# here (`_gated_ticks` does not stub `subprocess`), so the gates see them.


def _HeadShaGh(shas: list[str]) -> FakeGitHub:
    """`EventGhClient` whose event PR reports a head commit, which is what
    `enrich_event_detail` captures as the dispatch head for the settle gates.
    `shas` is consumed one per `pull_request` read; once empty, the last sha repeats
    (a PR head does not move on its own)."""
    gh = EventGhClient()
    left, current = list(shas), [shas[0]]

    def pull_request(*, number: int) -> PullRequestDetail:
        if left:
            current[0] = left.pop(0)
        return replace(_event_pr(gh.login), head_sha=current[0])

    gh.on["pull_request"] = pull_request
    return gh


class _DirtyWorktreeClient(RecordingHerdrClient):
    """The worker's agent run edits files it never commits: every worktree under
    repo/.worktrees is dirty when the agent settles."""

    def __init__(self, repo: Path, *, fails: bool = False) -> None:
        super().__init__()
        self.repo = repo
        self.fails = fails

    def agent_prompt_wait_with_watchdog(
        self,
        *,
        target: str,
        text: str,
        timeout_ms: int,
        poll_interval_s: float = 30.0,
        on_poll: Any = None,
    ) -> str:
        self.prompts.append(text)
        worktrees = self.repo / ".worktrees"
        if worktrees.is_dir():
            for wt in worktrees.iterdir():
                if wt.is_dir():
                    (wt / "leftover.txt").write_text("edited, never committed\n")
        if self.fails:
            raise HerdrCliError("agent prompt: timed out", exit_code=1)
        return "idle"


def _IssueOutcomeGh(
    numbers: list[int], *, comments: list[Json], cross_refs: list[Json]
) -> FakeGitHub:
    """`issues:opened` search + the issue detail the `commented_or_linked` gate reads:
    comment nodes and timeline cross-references for the polled issue, the real GraphQL
    shapes (__typename / createdAt / source), read by the real adapter."""
    gh = ScriptedIssueGh(numbers)
    detail = {
        "comments": {"nodes": comments},
        "timelineItems": {"nodes": cross_refs},
    }
    wire = GhWire(graphql_reply={"data": {"repository": {"issue": detail}}})
    gh.activity = read_wire(
        wire, lambda real: real.issue_activity(owner="test", repo="repo", number=9)
    )
    return gh


def _gated_ticks(
    job: Job,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    gh: FakeGitHub,
    client: RecordingHerdrClient,
) -> tuple[Path, Any]:
    """Register on one tick, then a `tick(minute)` callable for later ticks. Real
    `git` subprocess calls: the settle gates read real worktrees."""
    monkeypatch.setenv("HERDR_PLUGIN_STATE_DIR", str(tmp_path / "state"))
    history_path = tmp_path / "state" / "history.jsonl"
    config = RoutinesConfig(jobs=(job,))
    patch_dispatch(monkeypatch, "RealGhClient", lambda: gh)
    patch_dispatch(monkeypatch, "ensure_repo", lambda job: job.repo)
    t0 = datetime(2026, 10, 13, 5, 0, 0, tzinfo=UTC)
    run_tick(config, history_path, client=client, now=t0)  # type: ignore[arg-type]

    def tick(minute: int) -> Any:
        return run_tick(
            config,
            history_path,
            client=client,  # type: ignore[arg-type]
            now=t0 + timedelta(minutes=minute),
        )

    return history_path, tick


def _gate_attempt_records(history_path: Path, job_name: str) -> list[HistoryRecord]:
    return [
        r
        for r in read_job(history_path, job_name)
        if r.extra and "fix_worker_agent" in r.extra
    ]


def _extra(record: HistoryRecord) -> dict[str, Any]:
    return cast(dict[str, Any], record.extra or {})


def _verify_records(record: HistoryRecord) -> list[dict[str, Any]]:
    return cast(list[dict[str, Any]], _extra(record).get("verify", []))


def _seen_ids(record: HistoryRecord) -> list[str]:
    return cast(list[str], _extra(record).get("last_seen_event_ids", []))


def test_event_fix_worker_done_without_effect_recorded_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC1: a `prs:labels` event worker settles done having neither pushed the
    head branch nor replied — it is recorded failed with the gate's reason, and
    the event stays out of the watermark so the next tick retries it within
    `max_attempts_per_target`."""
    repo = _init_repo(tmp_path)
    _git("branch", EVENT_BRANCH, cwd=repo)
    job = _make_event_job(repo)
    gh = _HeadShaGh(["sha-before"])
    client = RecordingHerdrClient()
    history_path, tick = _gated_ticks(job, tmp_path, monkeypatch, gh, client)

    for minute in (1, 2, 3, 4):
        tick(minute)

    attempts = _gate_attempt_records(history_path, job.name)
    assert len(client.tab_creates) == 3, "three retries within the budget, then skip"
    assert [(a.state, _extra(a)["reason"]) for a in attempts] == [
        ("failed", "worker_pushed_nothing")
    ] * 3
    verdicts = {
        v["gate"]: (v["passed"], v["reason"]) for v in _verify_records(attempts[0])
    }
    assert verdicts == {
        "worktree_clean": (True, None),
        "pushed_or_replied": (False, "worker_pushed_nothing"),
    }

    # The event never joins the `handled` watermark, so it keeps being retried.
    watermark = {e for r in read_job(history_path, job.name) for e in _seen_ids(r)}
    assert EVENT_ID not in watermark

    # Until the per-event budget taps out, which is a `skipped` + notify, not a
    # record that pretends the work shipped.
    [skipped] = [
        r
        for r in read_job(history_path, job.name)
        if r.state == "skipped"
        and r.extra
        and r.extra.get("reason") == "max_attempts_exceeded"
    ]
    assert skipped.extra is not None and skipped.extra.get("event_id") == EVENT_ID


def test_event_worker_failure_reason_preserved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC2: a failing event worker's record keeps its own reason — a
    `_WorkerFailed` carries `worker_outcome.reason` (never the hardcoded
    `gate_failed`), and a gate-failed `done` carries the failing gate's reason."""
    repo = _init_repo(tmp_path)
    job = _make_event_job(repo)
    client = RecordingHerdrClient()

    patch_dispatch(
        monkeypatch,
        "_dispatch_event_worker",
        lambda **kwargs: _WorkerFailed(
            reason="agent_start_failed", error="boom", pane_id="p1"
        ),
    )
    history_path, tick = _gated_ticks(
        job, tmp_path, monkeypatch, _HeadShaGh(["sha-before"]), client
    )
    tick(1)
    [record] = _gate_attempt_records(history_path, job.name)
    assert record.state == "failed"
    assert record.extra is not None
    assert record.extra.get("reason") == "agent_start_failed"
    assert record.extra.get("error") == "boom"
    assert record.extra.get("reason") != "gate_failed"

    patch_dispatch(
        monkeypatch,
        "_dispatch_event_worker",
        lambda **kwargs: _WorkerSettled(
            state="done",
            pane_id="p2",
            report_path=None,
            final_agent_status="idle",
            session_id=None,
            worktree_path=str(repo),
        ),
    )
    tick(57)  # after the wait that follows a failed launch
    [record] = _gate_attempt_records(history_path, job.name)[1:]
    assert record.state == "failed"
    assert record.extra is not None
    # The event carries `prs:labels`' gate set, and `pushed_or_replied` fails with
    # the missing dispatch head — that gate's reason is the record's reason.
    assert {v["gate"]: (v["passed"], v["reason"]) for v in _verify_records(record)} == {
        "worktree_clean": (True, None),
        "pushed_or_replied": (False, "worker_verification_failed"),
    }
    assert record.extra.get("reason") == "worker_verification_failed"
    assert record.extra.get("reason") != "gate_failed"


def test_prs_labels_event_worker_done_gates_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC3: for `prs:labels`, a done event worker passes exactly the 070 gate set —
    the worktree `_dispatch_event_worker` returns is what `worktree_clean` reads,
    and the head sha `enrich_event_detail`'s `pr_view` reported at dispatch is
    passed as `dispatch_head_sha` (here the head moved since, so
    `pushed_or_replied` passes)."""
    repo = _init_repo(tmp_path)
    _git("branch", EVENT_BRANCH, cwd=repo)
    job = _make_event_job(repo)
    gh = _HeadShaGh(["sha-before", "sha-after"])
    client = RecordingHerdrClient()
    history_path, tick = _gated_ticks(job, tmp_path, monkeypatch, gh, client)

    tick(1)

    attempts = _gate_attempt_records(history_path, job.name)
    assert len(attempts) == 1 and len(client.tab_creates) == 1
    record = attempts[0]
    assert record.state == "done"
    assert record.extra is not None
    # A clean done is not a gate failure: no reason, the PR mirror's worktree.
    assert record.extra.get("reason") is None
    assert record.extra.get("worktree_path") == str(
        repo / ".worktrees" / f"event-{EVENT_ID}"
    )
    assert [(v["gate"], v["passed"]) for v in _verify_records(record)] == [
        ("worktree_clean", True),
        ("pushed_or_replied", True),
    ]

    # A passed event joins the watermark: the re-poll dispatches nothing.
    tick(2)
    assert len(client.tab_creates) == 1
    terminal = read_job(history_path, job.name)[-1]
    assert terminal.extra is not None
    assert EVENT_ID in _seen_ids(terminal)


def _issue_ticks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    gh: FakeGitHub,
) -> tuple[Path, Any, FakeGitHub, Job]:
    """The `issues:opened` shape: register, adopt an empty baseline on the first
    poll, return the `tick(minute)` callable, the fake (so the test can add the
    issue between polls) and the job."""
    repo = _init_repo(tmp_path)
    job = _issue_job(repo)
    client = RecordingHerdrClient()
    history_path, tick = _gated_ticks(job, tmp_path, monkeypatch, gh, client)
    tick(1)  # first poll: empty baseline adopted, nothing dispatched
    assert client.tab_creates == []
    return history_path, tick, gh, job


def test_issues_opened_event_worker_done_via_linked_pr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC4: for `issues:opened`, a done event worker passes the new
    `commented_or_linked` gate when a PR cross-referenced the issue since run
    start — the prompt told the worker to branch and open a PR, and the link
    proves the work shipped."""
    # A cross-reference stamped at the tick's own second: after run start.
    gh = _IssueOutcomeGh(
        numbers=[],
        comments=[],
        cross_refs=[
            {
                "__typename": "CrossReferencedEvent",
                "createdAt": "2026-10-13T05:02:00Z",
                "source": {"__typename": "PullRequest", "number": 12},
            }
        ],
    )
    history_path, tick, gh, job = _issue_ticks(tmp_path, monkeypatch, gh)

    gh.issues = _issues(9)
    tick(2)

    attempts = _gate_attempt_records(history_path, job.name)
    [record] = attempts
    assert record.state == "done"
    assert record.extra is not None
    assert record.extra.get("reason") is None
    assert {(v["gate"], v["passed"]) for v in _verify_records(record)} == {
        ("worktree_clean", True),
        ("commented_or_linked", True),
    }
    terminal = read_job(history_path, job.name)[-1]
    assert terminal.extra is not None
    assert "evt-issue-9" in _seen_ids(terminal)


def test_issues_opened_event_worker_done_via_comment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC5: for `issues:opened`, a done event worker also passes
    `commented_or_linked` when a new comment from a trusted author lands on the
    issue since run start (whole-second timestamps, GitHub's stamp has none)."""
    gh = _IssueOutcomeGh(
        numbers=[],
        comments=[
            {
                "author": {"login": "testuser"},
                "body": "Fixed by the PR I just opened.",
                "createdAt": "2026-10-13T05:02:00Z",
            }
        ],
        cross_refs=[],
    )
    history_path, tick, gh, job = _issue_ticks(tmp_path, monkeypatch, gh)

    gh.issues = _issues(9)
    tick(2)

    attempts = _gate_attempt_records(history_path, job.name)
    [record] = attempts
    assert record.state == "done"
    assert record.extra is not None
    assert record.extra.get("reason") is None
    assert {(v["gate"], v["passed"]) for v in _verify_records(record)} == {
        ("worktree_clean", True),
        ("commented_or_linked", True),
    }
    terminal = read_job(history_path, job.name)[-1]
    assert terminal.extra is not None
    assert "evt-issue-9" in _seen_ids(terminal)


def test_event_worker_dirty_worktree_reported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC7 (non-blocking): a gate-failed done caused by uncommitted changes is a
    first detection — reported and notified like the PR path — and a later tick
    is quiet about the same tree instead of re-notifying forever."""
    repo = _init_repo(tmp_path)
    _git("branch", EVENT_BRANCH, cwd=repo)
    job = _make_event_job(repo)
    gh = _HeadShaGh(["sha-before"])
    client = _DirtyWorktreeClient(repo)
    history_path, tick = _gated_ticks(job, tmp_path, monkeypatch, gh, client)
    wt_path = repo / ".worktrees" / f"event-{EVENT_ID}"

    tick(1)
    [record] = _gate_attempt_records(history_path, job.name)
    assert record.state == "failed"
    assert record.extra is not None
    assert record.extra.get("reason") == "worker_left_uncommitted_changes"
    assert record.extra.get("worktree_path") == str(wt_path)
    failing = {v["gate"]: (v["passed"], v["reason"]) for v in _verify_records(record)}
    assert failing["worktree_clean"] == (False, "worker_left_uncommitted_changes")

    # First detection tells a human once, with the worktree path.
    dirty = [
        n
        for n in client.notifications
        if "uncommitted changes" in f"{n[0]} {n[1]}".lower()
    ]
    assert len(dirty) == 1
    assert str(wt_path) in f"{dirty[0][0]} {dirty[0][1]}"

    # The next tick says nothing more about the same tree: the retained worktree is
    # refused as dirty before any agent runs, and already known.
    recorded, sent = read_job(history_path, job.name), list(client.notifications)
    tick(2)
    assert read_job(history_path, job.name) == recorded
    assert client.notifications == sent
    assert len(client.tab_creates) == 1


class _LeftoverSeeingClient(_DirtyWorktreeClient):
    """Records whether each worker starts among the edits an earlier one left."""

    def __init__(self, repo: Path, worktree: Path) -> None:
        super().__init__(repo, fails=True)
        self.worktree = worktree
        self.found_leftovers: list[bool] = []

    def agent_prompt_wait_with_watchdog(self, **kwargs: Any) -> str:
        assert self.worktree.is_dir()
        self.found_leftovers.append((self.worktree / "leftover.txt").exists())
        return super().agent_prompt_wait_with_watchdog(**kwargs)


def test_an_event_without_a_branch_gets_a_new_worktree_on_every_attempt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Issue 119: the edits a failed worker left in it do not block the event."""
    repo = _init_repo(tmp_path)
    job = _issue_job(repo)
    gh = ScriptedIssueGh([])
    client = _LeftoverSeeingClient(repo, repo / ".worktrees" / "event-evt-issue-9")
    history_path, tick = _gated_ticks(job, tmp_path, monkeypatch, gh, client)
    tick(1)  # adopts the open issues as the baseline
    gh.issues = _issues(9)

    tick(2)
    tick(3)

    assert client.found_leftovers == [False, False]
    attempts = _gate_attempt_records(history_path, job.name)
    assert [_extra(r)["attempt"] for r in attempts] == [0, 1]
    assert _refusals(history_path, job) == []


def test_verify_event_worker_rejects_unmapped_query(tmp_path: Path) -> None:
    """Issue 078 review: an unmapped query is a programming error, never a silent
    fallback to the PR gates (which would fail an issue-shaped event on a missing
    head SHA). The config loader's query set is closed, so this is unreachable via
    a job file; a direct call proves the loud-failure contract."""
    repo = _init_repo(tmp_path)
    job = _make_event_job(repo)
    worker = _WorkerSettled(
        state="done",
        pane_id="p",
        report_path=None,
        final_agent_status="idle",
        session_id=None,
    )
    event = GithubEvent(
        event_id="evt-unknown",
        number=9,
        title=AuthoredText(None, "Unknown"),
        head_ref=None,
        label=None,
        is_issue=True,
    )
    with pytest.raises(ValueError, match="no settle gates defined"):
        _verify_event_worker(
            job,
            gh=cast(Any, object()),
            run_id="r",
            now=datetime(2026, 10, 13, 5, 0, tzinfo=UTC),
            owner="test",
            repo="repo",
            query="issues:closed",
            event=event,
            worker=worker,
            trusted_review_authors=(),
        )


# -- issue 105: quota walls, the wait after one, and outages -------------------------------


class QuotaWallClient(RecordingHerdrClient):
    """While `walled`, every prompt ends on opencode 2's quota screen, reported as
    `status`: `idle` once it gives up, `blocked` on the modal."""

    def __init__(self, status: str = "idle") -> None:
        super().__init__()
        self.walled = False
        self.status = status

    def agent_prompt_wait_with_watchdog(
        self,
        *,
        target: str,
        text: str,
        timeout_ms: int,
        poll_interval_s: float = 30.0,
        on_poll: Any = None,
    ) -> str:
        self.prompts.append(text)
        return self.status if self.walled else "idle"

    def agent_read_visible(self, target: str, *, lines: int = 200) -> str:
        if not self.walled:
            return ""
        screen = (
            "quota_zen_free_limit_modal_blocked"
            if self.status == "blocked"
            else "quota_shaped_settled_error"
        )
        path = (
            Path(__file__).parent / "fixtures" / "opencode2_screens" / f"{screen}.txt"
        )
        return path.read_text()


def _failure_notifications(client: RecordingHerdrClient) -> list[str | None]:
    return [body for title, body, _ in client.notifications if title.endswith("failed")]


@pytest.mark.parametrize("status", ["idle", "blocked"])
def test_event_quota_wall_is_not_an_attempt_and_the_event_fires_after_the_wait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status: str
) -> None:
    repo = _init_repo(tmp_path)
    job = _make_event_job(repo, agent_kind="opencode", max_attempts_per_target=1)
    client = QuotaWallClient(status)
    tick = _event_ticks(job, tmp_path, monkeypatch, ScriptedEventGh([7]), client)
    history_path = tmp_path / "state" / "history.jsonl"

    client.walled = True
    tick(1)
    rows = read_job(history_path, job.name)
    sent = len(client.notifications)
    assert [
        _extra(r).get("reason")
        for r in rows
        if "event_id" in _extra(r) and r.state != "running"
    ] == ["quota_exhausted"]

    for minute in (2, 3, 4):
        assert "quota_wait" in tick(minute)

    assert len(client.prompts) == 1
    assert read_job(history_path, job.name) == rows
    assert len(client.notifications) == sent

    client.walled = False
    tick(57)
    assert _dispatched_numbers(client) == [7, 7]


def test_event_that_clears_and_returns_during_the_wait_fires_afterwards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_repo(tmp_path)
    job = _make_event_job(repo, agent_kind="opencode", max_workers_per_tick=2)
    gh = ScriptedEventGh([7])
    client = QuotaWallClient()
    tick = _event_ticks(job, tmp_path, monkeypatch, gh, client)

    tick(1)  # 7 is handled
    client.walled = True
    gh.prs = _labelled(7, 8)
    tick(2)  # 8 hits the wall
    client.walled = False
    gh.prs = _labelled(8)
    tick(3)  # 7 clears
    gh.prs = _labelled(7, 8)
    tick(4)  # 7 is back
    assert _dispatched_numbers(client) == [7, 8]

    tick(58)
    assert _dispatched_numbers(client) == [7, 8, 7, 8]


@pytest.mark.parametrize("outage", ["gh", "repo_sync"])
def test_event_poll_outage_notifies_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outage: str
) -> None:
    repo = _init_repo(tmp_path)
    job = _make_event_job(repo)
    gh = ScriptedEventGh([])
    client = RecordingHerdrClient()
    tick = _event_ticks(job, tmp_path, monkeypatch, gh, client)
    history_path = tmp_path / "state" / "history.jsonl"
    down = {"now": False}

    def ensure(job: Job) -> Path:
        if down["now"]:
            raise RuntimeError("could not resolve host: github.com")
        return job.repo

    patch_dispatch(monkeypatch, "ensure_repo", ensure)

    def set_outage(value: bool) -> None:
        if outage == "gh":
            gh.fail = {"open_prs"} if value else set()
        else:
            down["now"] = value

    set_outage(True)
    for minute in (1, 2, 3):
        assert "failed" in tick(minute)

    reason = "github_event_poll_failed" if outage == "gh" else "repo_sync_failed"
    assert _failure_notifications(client) == [reason]
    failed = [r for r in read_job(history_path, job.name) if r.state == "failed"]
    assert [_extra(r)["reason"] for r in failed] == [reason] * 3

    set_outage(False)
    tick(4)
    set_outage(True)
    tick(5)
    assert _failure_notifications(client) == [reason, reason]

    # It lasts: silent for a day, then told again.
    tick(5 + 12 * 60)
    assert _failure_notifications(client) == [reason] * 2
    tick(5 + 24 * 60)
    assert _failure_notifications(client) == [reason] * 3


def test_event_poll_outage_during_a_quota_wait_is_not_silent_the_second_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_repo(tmp_path)
    job = _make_event_job(repo, agent_kind="opencode")
    gh = ScriptedEventGh([7])
    client = QuotaWallClient()
    tick = _event_ticks(job, tmp_path, monkeypatch, gh, client)

    client.walled = True
    tick(1)
    before = len(_failure_notifications(client))
    gh.fail = {"open_prs"}
    tick(2)
    gh.fail = set()
    assert "quota_wait" in tick(3)
    gh.fail = {"open_prs"}
    tick(4)

    assert _failure_notifications(client)[before:] == ["github_event_poll_failed"] * 2


def test_event_refused_before_a_worker_starts_takes_no_worker_slot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With a cap of 1: an invalid head ref and a dirty worktree come first, and the third
    event still gets its worker; the fourth is left for a later tick."""

    repo = _init_repo(tmp_path)
    for number in (8, 9, 10):
        _git("branch", f"feature-{number}", cwd=repo)
    held = tmp_path / "held-8"
    _git("worktree", "add", str(held), "feature-8", cwd=repo)
    (held / "leftover.txt").write_text("edited, never committed\n")
    job = _make_event_job(repo)
    client = RecordingHerdrClient()
    gh = ScriptedEventGh([])
    gh.prs = [
        replace(p, head_ref="-bad") if p.number == 7 else p
        for p in _labelled(7, 8, 9, 10)
    ]
    history_path, tick = _gated_ticks(job, tmp_path, monkeypatch, gh, client)

    tick(1)

    (agent,) = client.agent_starts
    assert "-pr9" in agent
    records = read_job(history_path, job.name)
    assert [_extra(r)["reason"] for r in records if r.state == "skipped"] == [
        "invalid_head_ref",
        "worktree_reuse_not_clean",
    ]
    aggregate = _extra(records[-1])
    assert (
        aggregate["dispatched"],
        aggregate["skipped"],
        aggregate["skipped_over_cap"],
    ) == (1, 2, 1)


class MarkerOnScreenClient(QuotaWallClient):
    """The workers for the PRs in `numbers` have a quota marker on screen whatever the
    provider does."""

    def __init__(self, numbers: set[int]) -> None:
        super().__init__()
        self.numbers = numbers

    def agent_prompt_wait_with_watchdog(
        self,
        *,
        target: str,
        text: str,
        timeout_ms: int,
        poll_interval_s: float = 30.0,
        on_poll: Any = None,
    ) -> str:
        self.walled = any(f"-pr{n}-" in target for n in self.numbers)
        return super().agent_prompt_wait_with_watchdog(
            target=target, text=text, timeout_ms=timeout_ms
        )


def test_a_walled_event_lets_the_next_one_go_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_repo(tmp_path)
    job = _make_event_job(repo, agent_kind="opencode")
    client = MarkerOnScreenClient({7})
    tick = _event_ticks(job, tmp_path, monkeypatch, ScriptedEventGh([7, 8]), client)

    tick(1)
    tick(57)

    assert _dispatched_numbers(client) == [7, 8]


def test_event_worker_that_pushed_is_done_whatever_its_screen_shows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_repo(tmp_path)
    _git("branch", EVENT_BRANCH, cwd=repo)
    job = _make_event_job(repo, agent_kind="opencode")
    client = QuotaWallClient()
    client.walled = True
    history_path, tick = _gated_ticks(
        job, tmp_path, monkeypatch, _HeadShaGh(["sha-before", "sha-after"]), client
    )

    tick(1)

    [record] = _gate_attempt_records(history_path, job.name)
    assert record.state == "done"
    assert _extra(record).get("reason") is None
    assert _failure_notifications(client) == []


def test_quiet_poll_of_a_gated_job_writes_and_says_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The job is polled on every tick, so a poll with nothing new must cost a read only."""
    repo = _init_repo(tmp_path)
    job = _make_event_job(repo, notify_policy="terminal")
    client = RecordingHerdrClient()
    tick = _event_ticks(job, tmp_path, monkeypatch, ScriptedEventGh([]), client)

    for minute in (5, 10, 15):
        assert "no new events" in tick(minute)

    history = read_job(tmp_path / "state" / "history.jsonl", job.name)
    assert [r.state for r in history] == ["registered"]
    assert client.notifications == []


def test_an_event_out_of_attempts_is_reported_once_and_then_quiet(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It stays out of the watermark, so every later poll still sees it as new."""
    repo = _init_repo(tmp_path)
    job = _make_event_job(repo, max_attempts_per_target=1, notify_policy="terminal")
    client = StatusHerdrClient(["failed"])
    tick = _event_ticks(job, tmp_path, monkeypatch, ScriptedEventGh([7]), client)
    history = tmp_path / "state" / "history.jsonl"
    tick(5)
    fired, sent = len(read_job(history, job.name)), len(client.notifications)

    for minute in (10, 15, 20):
        tick(minute)

    [spent] = read_job(history, job.name)[fired:]
    assert _extra(spent)["reason"] == "max_attempts_exceeded"
    [(title, _, _)] = client.notifications[sent:]
    assert title == f"herdr-routines: {job.name} skipped"


def test_quiet_poll_records_a_cleared_event_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The one quiet poll that matters: without its watermark the event could not fire
    again when it comes back."""
    repo = _init_repo(tmp_path)
    job = _make_event_job(repo)
    gh = ScriptedEventGh([7])
    client = RecordingHerdrClient()
    tick = _event_ticks(job, tmp_path, monkeypatch, gh, client)
    history = tmp_path / "state" / "history.jsonl"
    tick(5)
    fired = len(read_job(history, job.name))

    gh.prs = _labelled()
    tick(10)
    tick(15)
    cleared = read_job(history, job.name)[fired:]
    assert [(r.extra or {}).get("last_seen_event_ids") for r in cleared] == [[]]

    gh.prs = _labelled(7)
    tick(20)
    assert _dispatched_numbers(client) == [7, 7]


# -- issue 109: the fallback model after a quota wall ----------------------------------


class _EndingsClient(QuotaWallClient):
    """Each prompt ends as the next of `endings`, then "ok": "wall" settles with the quota
    screen showing, "killed" is stopped by the watchdog."""

    def __init__(self, *endings: str) -> None:
        super().__init__()
        self.endings = list(endings)

    def agent_prompt_wait_with_watchdog(
        self,
        *,
        target: str,
        text: str,
        timeout_ms: int,
        poll_interval_s: float = 30.0,
        on_poll: Any = None,
    ) -> str:
        ending = self.endings.pop(0) if self.endings else "ok"
        self.walled = ending == "wall"
        self.prompts.append(text)
        if ending == "killed":
            wall = "Free usage exceeded"
            raise PromptWatchdogKilled("killed", marker=wall, screen_text=wall)
        return "idle"


def _two_model_event(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    client: _EndingsClient,
    shas: list[str],
) -> tuple[Job, Path, Any]:
    repo = _init_repo(tmp_path)
    _git("branch", EVENT_BRANCH, cwd=repo)
    job = _make_event_job(
        repo,
        agent_kind="opencode",
        model="vendor/first",
        fallback_model="vendor/second",
        notify_policy="always",
    )
    history_path, tick = _gated_ticks(
        job, tmp_path, monkeypatch, _HeadShaGh(shas), client
    )
    return job, history_path, tick


@pytest.mark.parametrize(
    ("endings", "shas"),
    [
        # Dispatch, the gates before the fallback, then the gates that decide the row.
        (("wall",), ["sha-before", "sha-before", "sha-after"]),
        (("killed",), ["sha-before", "sha-after"]),
        (("killed", "wall"), ["sha-before", "sha-after"]),
    ],
    ids=["settled_on_wall", "killed", "fallback_pushed_with_a_marker"],
)
def test_a_walled_event_worker_is_followed_by_one_on_the_fallback_model(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    endings: tuple[str, ...],
    shas: list[str],
) -> None:
    client = _EndingsClient(*endings)
    job, history_path, tick = _two_model_event(tmp_path, monkeypatch, client, shas)

    tick(1)

    [record] = _gate_attempt_records(history_path, job.name)
    assert record.state == "done"
    assert _extra(record)["fallback_model"] == "vendor/second"
    assert len(client.prompts) == 2
    assert [body for _, body, _ in client.notifications] == [
        "via fallback_model=vendor/second"
    ]
    assert "quota_wait" not in tick(2).summaries[0]


def test_two_walled_event_workers_give_one_row_and_start_the_wait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _EndingsClient("wall", "wall")
    job, history_path, tick = _two_model_event(
        tmp_path, monkeypatch, client, ["sha-before"]
    )

    tick(1)

    [record] = _gate_attempt_records(history_path, job.name)
    assert _extra(record)["reason"] == "quota_exhausted"
    assert _extra(record)["fallback_model"] == "vendor/second"
    assert "quota_wait" in tick(2).summaries[0]
    assert len(client.prompts) == 2


def test_a_walled_event_worker_that_already_pushed_gets_no_second_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _EndingsClient("wall")
    job, history_path, tick = _two_model_event(
        tmp_path, monkeypatch, client, ["sha-before", "sha-after"]
    )

    tick(1)

    [record] = _gate_attempt_records(history_path, job.name)
    assert record.state == "done"
    assert "fallback_model" not in _extra(record)
    assert len(client.prompts) == 1


# -- issue 113: how an event run's endings are told -----------------------------------------


def _blocked_bodies(client: RecordingHerdrClient) -> list[str]:
    return [body or "" for title, body, _ in client.notifications if "blocked" in title]


@pytest.mark.parametrize("fails", [False, True], ids=["settled", "timed_out"])
def test_edits_an_event_worker_leaves_are_told_with_their_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fails: bool
) -> None:
    repo = _init_repo(tmp_path)
    _git("branch", EVENT_BRANCH, cwd=repo)
    client = _DirtyWorktreeClient(repo, fails=fails)
    _, tick = _gated_ticks(
        _make_event_job(repo),
        tmp_path,
        monkeypatch,
        _HeadShaGh(["sha-before"]),
        client,
    )

    tick(1)

    (tree,) = (repo / ".worktrees").iterdir()
    (body,) = _blocked_bodies(client)
    assert str(tree) in body
    tick(2)  # the refusal that follows is not a second message
    assert len(_blocked_bodies(client)) == 1


def test_a_tree_cleaned_by_hand_and_dirtied_by_the_next_worker_is_told_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_repo(tmp_path)
    _git("branch", EVENT_BRANCH, cwd=repo)
    client = _DirtyWorktreeClient(repo)
    _, tick = _gated_ticks(
        _make_event_job(repo),
        tmp_path,
        monkeypatch,
        _HeadShaGh(["sha-before"]),
        client,
    )

    tick(1)
    (tree,) = (repo / ".worktrees").iterdir()
    (tree / "leftover.txt").unlink()
    tick(2)

    assert len(client.prompts) == 2
    assert len(_blocked_bodies(client)) == 2


class _ReportingClient(RecordingHerdrClient):
    """The worker writes the report its prompt asks for."""

    def agent_prompt_wait_with_watchdog(
        self,
        *,
        target: str,
        text: str,
        timeout_ms: int,
        poll_interval_s: float = 30.0,
        on_poll: Any = None,
    ) -> str:
        found = re.search(r"\S*/auto-event-[\w.-]+\.md", text)
        assert found is not None
        Path(found[0]).write_text("report\n")
        return super().agent_prompt_wait_with_watchdog(
            target=target, text=text, timeout_ms=timeout_ms
        )


def test_the_final_row_of_a_one_event_run_names_that_events_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_repo(tmp_path)
    _git("branch", EVENT_BRANCH, cwd=repo)
    job = _make_event_job(repo)
    history_path, tick = _gated_ticks(
        job, tmp_path, monkeypatch, _HeadShaGh(["sha-before"]), _ReportingClient()
    )

    tick(1)

    final = read_job(history_path, job.name)[-1]
    assert final.extra is not None
    assert final.extra["trigger"] == "event"
    (attempt,) = _gate_attempt_records(history_path, job.name)
    assert final.extra["report"] == _extra(attempt)["report_path"]


def test_a_failed_poll_does_not_make_the_same_quota_wall_news_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_repo(tmp_path)
    job = _make_event_job(repo, agent_kind="opencode")
    gh = ScriptedEventGh([7])
    client = QuotaWallClient()
    client.walled = True
    tick = _event_ticks(job, tmp_path, monkeypatch, gh, client)

    tick(1)
    gh.fail = {"open_prs"}
    tick(2)
    gh.fail = set()
    tick(70)

    assert len(client.prompts) == 2
    walls = [b for _, b, _ in client.notifications if "quota" in (b or "")]
    assert len(walls) == 1


# -- issue 122: a watermark says how it was read ---------------------------------------------


@dataclass(frozen=True, slots=True)
class Read:
    """How an event job is configured to read GitHub, and who `gh` is logged in as."""

    query: str = "issues:opened"
    repo: str = "test/repo"
    match: GithubEventMatch = field(default_factory=GithubEventMatch)
    trusted: tuple[str, ...] = ("alice",)
    login: str = "testuser"

    @property
    def check(self) -> GateCheck:
        return GateCheck(
            kind="github_event", query=self.query, repo=self.repo, match=self.match
        )


@dataclass(frozen=True, slots=True)
class Item:
    """One open issue or PR, whichever the query lists."""

    number: int
    author: str = "alice"
    label: str = "go"


READ = Read()
OTHER_REPO = Read(repo="test/other")

# Before, after, and an issue open all along that passes only after.
CHANGED_READS = [
    pytest.param(READ, OTHER_REPO, Item(3), id="repository"),
    pytest.param(
        Read(match={"label": "go"}),
        Read(match={"label": "ready"}),
        Item(3, label="ready"),
        id="match_label",
    ),
    pytest.param(
        Read(match={"author": "alice"}),
        Read(match={"author": "Alice"}),
        Item(3, author="Alice"),
        id="match_author_letter_case",
    ),
    pytest.param(
        READ, Read(trusted=("alice", "bob")), Item(3, author="bob"), id="trusted_author"
    ),
    pytest.param(READ, Read(login="bob"), Item(3, author="bob"), id="gh_login"),
]
SAME_READS = [
    pytest.param(READ, Read(repo="Test/Repo"), id="repository_letter_case"),
    pytest.param(
        Read(trusted=("alice", "bob")),
        Read(trusted=("Bob", "alice", "BOB")),
        id="trusted_authors_spelled_differently",
    ),
]
PR_QUERIES = ["prs:labels", "ci:failed"]
# Before, after, and the PRs open before. The PRs #7 by alice and #8 by bob match after.
PR_READS = [
    pytest.param(
        Read(match={"author": "alice"}),
        READ,
        [Item(7), Item(8, author="bob")],
        id="match_author",
    ),
    pytest.param(READ, Read(trusted=("alice", "bob")), [Item(7)], id="trusted_authors"),
]


def before_the_facts(job_name: str, *event_ids: str) -> HistoryRecord:
    """The row of an `issues:opened` poll as written before issue 122."""
    return HistoryRecord(
        ts=datetime(2026, 10, 13, 4, 0, tzinfo=UTC),
        job=job_name,
        state="done",
        extra={
            "trigger": "event",
            "phase": "event_poll",
            "query": "issues:opened",
            "polled": len(event_ids),
            "last_seen_event_ids": list(event_ids),
        },
    )


def _reading_ticks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, client: RecordingHerdrClient
) -> tuple[Path, Callable[..., list[int]]]:
    """A registered job whose configuration may change from one tick to the next. The
    returned call ticks once and answers the numbers it started a worker for."""
    monkeypatch.setenv("HERDR_PLUGIN_STATE_DIR", str(tmp_path / "state"))
    history_path = tmp_path / "state" / "history.jsonl"
    gh = EventGhClient(events=False)
    patch_dispatch(monkeypatch, "RealGhClient", lambda: gh)
    patch_dispatch(monkeypatch, "ensure_repo", lambda job: job.repo)
    patch_dispatch(monkeypatch, "subprocess", MockSubprocess())
    patch_dispatch(monkeypatch, "_verify_event_worker", lambda *a, **k: ())
    repo = _init_repo(tmp_path)
    minute = 0

    def tick(read: Read, items: Sequence[Item] = (), *, after: int = 1) -> list[int]:
        nonlocal minute
        minute += after
        job = _make_event_job(
            repo, checks=(read.check,), agent_kind="opencode", max_workers_per_tick=5
        )
        gh.login = read.login
        gh.issues = [issue(i.number, author=i.author, labels=(i.label,)) for i in items]
        gh.prs = [
            pr(i.number, author=i.author, labels=(i.label,), checks=(check(),))
            for i in items
        ]
        sent = len(_dispatched_numbers(client))
        run_tick(
            RoutinesConfig(jobs=(job,), trusted_review_authors=read.trusted),
            history_path,
            client=client,  # type: ignore[arg-type]
            now=datetime(2026, 10, 13, 5, 0, tzinfo=UTC) + timedelta(minutes=minute),
        )
        return _dispatched_numbers(client)[sent:]

    tick(READ)
    return history_path, tick


@pytest.mark.parametrize(("before", "after", "older"), CHANGED_READS)
def test_issues_read_another_way_are_a_new_baseline(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    before: Read,
    after: Read,
    older: Item,
) -> None:
    _, tick = _reading_ticks(tmp_path, monkeypatch, RecordingHerdrClient())
    # Another repository has other issues.
    tick(before, [Item(1), older] if before.repo == after.repo else [Item(1)])

    assert tick(after, [older]) == []
    assert tick(after, [replace(older, number=9), older]) == [9]


@pytest.mark.parametrize(
    "between", [OTHER_REPO, Read(query="prs:labels")], ids=["repository", "query"]
)
def test_issues_opened_while_the_job_read_something_else_are_a_new_baseline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, between: Read
) -> None:
    _, tick = _reading_ticks(tmp_path, monkeypatch, RecordingHerdrClient())
    tick(READ, [Item(1)])
    tick(between)

    assert tick(READ, [Item(1), Item(2)]) == []
    assert tick(READ, [Item(1), Item(2), Item(3)]) == [3]


def test_a_quiet_poll_says_once_how_an_older_watermark_was_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    history_path, tick = _reading_ticks(tmp_path, monkeypatch, RecordingHerdrClient())
    append(history_path, before_the_facts("on-label-pr", "evt-issue-1"))
    rows = len(read_job(history_path, "on-label-pr"))

    assert tick(READ, [Item(1)]) == []
    assert tick(READ, [Item(1)]) == []

    [row] = read_job(history_path, "on-label-pr")[rows:]
    assert _extra(row)["gate"] == "passed"
    assert _extra(row)["last_seen_event_ids"] == ["evt-issue-1"]
    assert _extra(row)["repo"] == "test/repo"
    assert _extra(row)["match"] == {}
    assert _extra(row)["trusted_authors"] == ["alice", "testuser"]
    assert tick(OTHER_REPO, [Item(3)]) == []


def test_only_the_latest_watermark_is_compared(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The older row does not say how it was read, so it would count for any read."""
    history_path, tick = _reading_ticks(tmp_path, monkeypatch, RecordingHerdrClient())
    append(history_path, before_the_facts("on-label-pr", "evt-issue-1"))

    assert tick(READ, [Item(1), Item(2)]) == [2]
    assert tick(OTHER_REPO, [Item(3)]) == []


@pytest.mark.parametrize("query", PR_QUERIES)
def test_the_same_pr_number_in_another_repository_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, query: str
) -> None:
    _, tick = _reading_ticks(tmp_path, monkeypatch, RecordingHerdrClient())
    here, there = replace(READ, query=query), replace(OTHER_REPO, query=query)
    assert tick(here, [Item(7)]) == [7]

    assert tick(there, [Item(7)]) == [7]
    assert tick(there, [Item(7)]) == []


@pytest.mark.parametrize("query", PR_QUERIES)
@pytest.mark.parametrize(("before", "after", "open_before"), PR_READS)
def test_a_handled_pr_stays_handled_when_more_prs_match(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    query: str,
    before: Read,
    after: Read,
    open_before: list[Item],
) -> None:
    _, tick = _reading_ticks(tmp_path, monkeypatch, RecordingHerdrClient())
    assert tick(replace(before, query=query), open_before) == [7]

    both = [Item(7), Item(8, author="bob")]
    assert tick(replace(after, query=query), both) == [8]
    assert tick(replace(after, query=query), both) == []


@pytest.mark.parametrize(("before", "after"), SAME_READS)
def test_the_same_read_spelled_differently_keeps_its_watermark(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, before: Read, after: Read
) -> None:
    _, tick = _reading_ticks(tmp_path, monkeypatch, RecordingHerdrClient())
    tick(before, [Item(1)])

    assert tick(after, [Item(1), Item(2)]) == [2]


@pytest.mark.parametrize(
    ("polls", "walled", "latest"),
    [
        ([[Item(1)], [Item(1), Item(2)]], False, {"gate": "passed", "dispatched": 1}),
        ([[Item(1), Item(2)], [Item(1)]], False, {"gate": "passed", "polled": 1}),
        (
            [[Item(1)], [Item(1), Item(2)], [Item(2)]],
            True,
            {"reason": "quota_wait"},
        ),
    ],
    ids=["final", "quiet", "quota_wait"],
)
def test_every_row_with_a_watermark_is_compared(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    polls: list[list[Item]],
    walled: bool,
    latest: dict[str, object],
) -> None:
    client = QuotaWallClient()
    client.walled = walled
    history_path, tick = _reading_ticks(tmp_path, monkeypatch, client)
    for items in polls:
        tick(Read(match={"label": "go"}), items)
    row = _extra(read_job(history_path, "on-label-pr")[-1])
    assert latest.items() <= row.items()
    client.walled = False

    after = Read(match={"label": "ready"})
    assert tick(after, [Item(3, label="ready")], after=60) == []


def test_history_json_shows_how_every_watermark_was_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    client = QuotaWallClient()
    _, tick = _reading_ticks(tmp_path, monkeypatch, client)
    tick(READ, [Item(1)])  # baseline
    tick(READ, [Item(1), Item(2)])  # a worker: its own row and the run's
    tick(READ, [Item(2)])  # quiet, #1 is closed
    client.walled = True
    tick(READ, [Item(2), Item(3)])  # the wall
    tick(READ, [Item(3)])  # the wait, #2 is closed
    capsys.readouterr()

    assert cli.main(["history", "on-label-pr", "--json"]) == 0

    rows = json.loads(capsys.readouterr().out)
    read = [
        (r.get("repo"), r.get("match"), r.get("trusted_authors"))
        for r in rows
        if "last_seen_event_ids" in r
    ]
    assert read == [("test/repo", {}, ["alice", "testuser"])] * 6


# -- issue 117: an event that keeps hitting the quota wall is tried once a day -------------


def test_an_event_that_always_matches_is_tried_once_a_day_after_eight_walls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_repo(tmp_path)
    job = _make_event_job(repo, agent_kind="opencode")
    client = MarkerOnScreenClient({7})
    tick = _event_ticks(job, tmp_path, monkeypatch, ScriptedEventGh([7]), client)
    history_path = tmp_path / "state" / "history.jsonl"
    for hour in range(8):
        tick(1 + 60 * hour)
    last = 1 + 60 * 7
    assert _dispatched_numbers(client) == [7] * 8
    rows = read_job(history_path, job.name)
    sent = len(client.notifications)

    for minute in range(last + 5, last + 23 * 60 + 55, 5):
        tick(minute)

    assert _dispatched_numbers(client) == [7] * 8
    assert read_job(history_path, job.name) == rows
    assert len(client.notifications) == sent

    # A timer that fires a few minutes early still tries it that day.
    tick(last + 23 * 60 + 56)
    tick(last + 24 * 60 + 1)

    assert _dispatched_numbers(client) == [7] * 9
    (told,) = client.notifications[sent:]
    assert "failure marker matched" in (told[1] or "")


def test_an_event_in_its_daily_wait_lets_a_new_one_run_and_still_fires_later(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_repo(tmp_path)
    job = _make_event_job(repo, agent_kind="opencode")
    gh = ScriptedEventGh([7])
    client = MarkerOnScreenClient({7})
    tick = _event_ticks(job, tmp_path, monkeypatch, gh, client)
    for hour in range(8):
        tick(1 + 60 * hour)

    gh.prs = _labelled(7, 8)
    summary = tick(1 + 60 * 8)
    tick(1 + 60 * 9)
    assert _dispatched_numbers(client) == [7] * 8 + [8]
    assert "skipped=1" in summary

    tick(1 + 60 * 31)
    assert _dispatched_numbers(client) == [7] * 8 + [8, 7]


# -- issue 125: a polled run is in history while its workers run ------------------------


class _TickKilled(BaseException):
    """The tick's process dies: no `except Exception` runs, and its locks are released."""


class _PerEventClient(RecordingHerdrClient):
    """The worker of an event in `kills` gets the tick killed, one of an event in `fails`
    fails, and any other is done."""

    def __init__(
        self, *, kills: tuple[int, ...] = (), fails: tuple[int, ...] = ()
    ) -> None:
        super().__init__()
        self.kills = kills
        self.fails = fails

    def agent_prompt_wait_with_watchdog(
        self,
        *,
        target: str,
        text: str,
        timeout_ms: int,
        poll_interval_s: float = 30.0,
        on_poll: Any = None,
    ) -> str:
        self.prompts.append(text)
        number = _dispatched_numbers(self)[-1]
        if number in self.kills:
            raise _TickKilled
        return "failed" if number in self.fails else "idle"


def _polled(
    job: Job,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    client: RecordingHerdrClient,
    *,
    events: list[int],
) -> tuple[Path, Callable[[int], None]]:
    """`_event_ticks` whose `tick(minute)` survives a killed tick, as the timer does."""
    # The fake client lists no agents to reap after a reboot.
    patch_dispatch(monkeypatch, "system_boot_epoch", lambda: None)
    run = _event_ticks(job, tmp_path, monkeypatch, ScriptedEventGh(events), client)

    def tick(minute: int) -> None:
        with suppress(_TickKilled):
            run(minute)

    return tmp_path / "state" / "history.jsonl", tick


def _raise_on_sync(
    monkeypatch: pytest.MonkeyPatch, nth: int, error: BaseException
) -> None:
    """The `nth` sync of the checkout raises. A poll syncs once, then once per worker."""
    syncs: list[Job] = []

    def ensure_repo(job: Job) -> Path:
        syncs.append(job)
        if len(syncs) == nth:
            raise error
        return job.repo

    patch_dispatch(monkeypatch, "ensure_repo", ensure_repo)


def _out_of_attempts(history_path: Path, job: Job) -> list[int]:
    return [
        _extra(r)["event_number"]
        for r in read_job(history_path, job.name)
        if _extra(r).get("reason") == "max_attempts_exceeded"
    ]


def test_status_says_running_while_the_workers_of_a_poll_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    job = _make_event_job(_init_repo(tmp_path), max_workers_per_tick=2)
    config = RoutinesConfig(jobs=(job,))
    monkeypatch.setattr(cli, "_load_config_or_exit", lambda args: config)

    def status() -> str:
        capsys.readouterr()
        assert cli.main(["status"]) == 0
        return capsys.readouterr().out.strip()

    seen: list[str] = []

    class LookingClient(RecordingHerdrClient):
        def agent_prompt_wait_with_watchdog(self, **kwargs: Any) -> str:
            seen.append(status())
            return super().agent_prompt_wait_with_watchdog(**kwargs)

    client = LookingClient()
    history_path, _ = _polled(job, tmp_path, monkeypatch, client, events=[7, 8])
    # Ticked at the real time, the clock `status` reads.
    now = datetime.now(UTC)
    run_tick(config, history_path, client=client, now=now)  # type: ignore[arg-type]

    assert _dispatched_numbers(client) == [7, 8]
    assert [line.endswith("; running") for line in seen] == [True, True], seen
    assert not status().endswith("; running")


def test_a_poll_killed_during_a_worker_is_closed_and_told_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    job = _make_event_job(_init_repo(tmp_path))
    client = _PerEventClient(kills=(7,))
    history_path, tick = _polled(job, tmp_path, monkeypatch, client, events=[7])

    tick(1)
    killed = read_job(history_path, job.name)
    tick(10)  # within the 10 minutes of the worker and the margin of 5
    assert read_job(history_path, job.name) == killed
    assert _dispatched_numbers(client) == [7]

    client.kills = ()
    for minute in (20, 25, 30):
        tick(minute)

    [ending] = [
        r
        for r in read_job(history_path, job.name)
        if _extra(r).get("reason") == "stale_running_record"
    ]
    assert ending.state == "interrupted_unknown"
    assert ending.run_id == killed[-1].run_id
    assert _extra(ending)["trigger"] == "event"
    assert _failure_notifications(client) == ["stale_running_record"]


def test_an_event_whose_worker_always_kills_the_tick_stops_being_started(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    job = _make_event_job(_init_repo(tmp_path), max_attempts_per_target=2)
    client = _PerEventClient(kills=(7,))
    history_path, tick = _polled(job, tmp_path, monkeypatch, client, events=[7])

    for minute in (1, 20, 40, 60, 80):
        tick(minute)

    assert _dispatched_numbers(client) == [7, 7]
    assert _out_of_attempts(history_path, job) == [7]
    told = [b for _, b, _ in client.notifications if "max_attempts" in (b or "")]
    assert len(told) == 1


@pytest.mark.parametrize(("budget", "workers"), [(1, [7, 8]), (2, [7, 8, 8])])
def test_a_kill_during_the_second_worker_costs_only_the_second_event(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, budget: int, workers: list[int]
) -> None:
    job = _make_event_job(
        _init_repo(tmp_path), max_workers_per_tick=2, max_attempts_per_target=budget
    )
    client = _PerEventClient(kills=(8,))
    history_path, tick = _polled(job, tmp_path, monkeypatch, client, events=[7, 8])

    for minute in (1, 30, 60, 90):
        tick(minute)

    assert _dispatched_numbers(client) == workers
    assert _out_of_attempts(history_path, job) == [8]
    [first] = [
        r
        for r in _gate_attempt_records(history_path, job.name)
        if _extra(r)["event_number"] == 7
    ]
    assert first.state == "done"


def test_a_failed_worker_and_a_killed_one_each_cost_their_own_event_one_attempt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    job = _make_event_job(
        _init_repo(tmp_path), max_workers_per_tick=2, max_attempts_per_target=2
    )
    client = _PerEventClient(fails=(7,), kills=(8,))
    history_path, tick = _polled(job, tmp_path, monkeypatch, client, events=[7, 8])

    for minute in (1, 30, 60, 90):
        tick(minute)

    assert _dispatched_numbers(client) == [7, 8, 7, 8]
    assert _out_of_attempts(history_path, job) == [7, 8]


def test_a_kill_between_two_workers_costs_the_second_event_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    job = _make_event_job(
        _init_repo(tmp_path), max_workers_per_tick=2, max_attempts_per_target=1
    )
    client = RecordingHerdrClient()
    history_path, tick = _polled(job, tmp_path, monkeypatch, client, events=[7, 8])
    _raise_on_sync(monkeypatch, 3, _TickKilled())

    tick(1)
    assert _dispatched_numbers(client) == [7]
    for minute in (30, 60):
        tick(minute)

    assert _dispatched_numbers(client) == [7, 8]
    assert _out_of_attempts(history_path, job) == []


def test_a_kill_after_a_worker_left_edits_does_not_tell_of_them_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_repo(tmp_path)
    for number in (7, 8):
        _git("branch", f"feature-{number}", cwd=repo)
    job = _make_event_job(repo, max_workers_per_tick=2)
    client = _DirtyWorktreeClient(repo, fails=True)
    patch_dispatch(monkeypatch, "system_boot_epoch", lambda: None)
    history_path, tick = _gated_ticks(
        job, tmp_path, monkeypatch, ScriptedEventGh([7, 8]), client
    )
    _raise_on_sync(monkeypatch, 3, _TickKilled())

    with pytest.raises(_TickKilled):
        tick(1)
    for minute in (30, 31):
        tick(minute)

    # The later polls ran: event 8 got its worker, and each tree is told of once.
    assert _dispatched_numbers(client) == [7, 8]
    [ending] = [
        r for r in read_job(history_path, job.name) if r.state == "interrupted_unknown"
    ]
    assert _extra(ending)["event_number"] == 7
    blocked = [t for t, _, _ in client.notifications if t.endswith("blocked")]
    assert blocked == [
        f"herdr-routines: {job.name} event evt-pr-{n}-{EVENT_LABEL} blocked"
        for n in (7, 8)
    ]


def test_a_checkout_that_gets_busy_between_two_workers_closes_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    job = _make_event_job(_init_repo(tmp_path), max_workers_per_tick=2)
    client = RecordingHerdrClient()
    history_path, tick = _polled(job, tmp_path, monkeypatch, client, events=[7, 8])
    _raise_on_sync(monkeypatch, 3, CheckoutBusy("held by another job"))

    tick(1)
    last = read_job(history_path, job.name)[-1]
    assert (last.state, _extra(last)["reason"]) == ("skipped", "checkout_busy")
    # The next tick is not held back by an open run, and the first event is done.
    tick(2)

    assert _dispatched_numbers(client) == [7, 8]


def test_a_worker_whose_start_raises_uses_up_an_attempt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class NoTabClient(RecordingHerdrClient):
        def tab_create(self, *, cwd: Any, label: Any = None) -> str:
            super().tab_create(cwd=cwd, label=label)
            raise ValueError("no tab")

    job = _make_event_job(_init_repo(tmp_path), max_attempts_per_target=1)
    client = NoTabClient()
    history_path, tick = _polled(job, tmp_path, monkeypatch, client, events=[7])

    for minute in (1, 2, 3):
        tick(minute)

    assert len(client.tab_creates) == 1
    endings = [
        _extra(r)["reason"]
        for r in read_job(history_path, job.name)
        if r.state == "failed"
    ]
    assert endings == ["unexpected_error"]
    assert _out_of_attempts(history_path, job) == [7]


def test_a_poll_that_cannot_make_the_worktree_writes_no_running_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The repository has no branch EVENT_BRANCH, so `git worktree add` fails.
    job = _make_event_job(_init_repo(tmp_path))
    client = RecordingHerdrClient()
    history_path, tick = _gated_ticks(
        job, tmp_path, monkeypatch, EventGhClient(), client
    )

    tick(1)

    [attempt] = _gate_attempt_records(history_path, job.name)
    assert _extra(attempt)["reason"] == "worktree_creation_failed"
    states = [r.state for r in read_job(history_path, job.name)]
    assert states == ["registered", "failed", "failed"]


# -- issue 121: a launch that starts no agent costs no attempt, and has its own limit ------

# What herdr 0.9.5 answers for a binary that does not exist, or that exits at once.
START_TIMEOUT = (
    'herdr server error running agent start: {"code":"timeout",'
    '"message":"timed out waiting for agent startup"}'
)


class _LaunchClient(_PerEventClient):
    """`_PerEventClient` for which no agent starts while `broken`."""

    def __init__(
        self, *, kills: tuple[int, ...] = (), fails: tuple[int, ...] = ()
    ) -> None:
        super().__init__(kills=kills, fails=fails)
        self.broken = True
        self.launches = 0

    def agent_start(self, **kwargs: Any) -> None:
        self.launches += 1
        if self.broken:
            raise HerdrCliError(START_TIMEOUT, exit_code=1)
        super().agent_start(**kwargs)


def _every_5_minutes(
    tick: Callable[[int], None], *, hours: tuple[float, float]
) -> None:
    start, end = hours
    for minute in range(int(start * 60) + 5, int(end * 60) + 1, 5):
        tick(minute)


def _by_hand(
    job: Job, history_path: Path, client: RecordingHerdrClient, *, hour: float
) -> None:
    """What `herdr-routines run` does, `hour` hours after the job was registered."""
    at = datetime(2026, 10, 13, 5, 0, tzinfo=UTC) + timedelta(hours=hour)
    dispatch_manual_occurrence(
        job,
        history_path,
        Occurrence(make_run_id(job.name, at), HistoryExtra(trigger="manual")),
        client=client,  # type: ignore[arg-type]
        now=at,
    )


def _started_attempts(history_path: Path, job: Job) -> list[int]:
    """The `attempt` of each worker whose agent started."""
    return [
        _extra(r)["attempt"]
        for r in _gate_attempt_records(history_path, job.name)
        if _extra(r).get("reason") != "agent_start_failed"
    ]


def _given_up(history_path: Path, job: Job) -> list[HistoryRecord]:
    return [
        r
        for r in read_job(history_path, job.name)
        if _extra(r).get("reason") == "launch_limit_reached"
    ]


def test_an_event_whose_launches_failed_keeps_all_its_attempts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    job = _make_event_job(_init_repo(tmp_path))
    client = _LaunchClient(fails=(7,))
    history_path, tick = _polled(job, tmp_path, monkeypatch, client, events=[7])
    _every_5_minutes(tick, hours=(0, 20.5))
    assert client.launches == 23

    client.broken = False
    _every_5_minutes(tick, hours=(20.5, 22))

    assert _started_attempts(history_path, job) == [0, 1, 2]
    assert _out_of_attempts(history_path, job) == [7]
    assert _given_up(history_path, job) == []


def test_an_event_whose_launches_keep_failing_is_stopped_with_one_row_and_one_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    job = _make_event_job(_init_repo(tmp_path))
    client = _LaunchClient()
    history_path, tick = _polled(job, tmp_path, monkeypatch, client, events=[7])
    _every_5_minutes(tick, hours=(0, 22.5))
    rows, told = read_job(history_path, job.name), list(client.notifications)

    _every_5_minutes(tick, hours=(22.5, 30))

    assert client.launches == 24
    [row] = _given_up(history_path, job)
    assert (row.state, _extra(row)["event_number"]) == ("skipped", 7)
    assert _extra(row)["error"] == f"agent_start_failed: {START_TIMEOUT}"
    [body] = [b or "" for t, b, _ in client.notifications if t.endswith("given up")]
    assert "24 launches in a row started no agent" in body
    assert "last: agent_start_failed" in body
    assert f"`herdr-routines run {job.name}`" in body
    # The polls after the stop leave no trace at all.
    assert read_job(history_path, job.name) == rows
    assert client.notifications == told


def test_a_fault_of_12_hours_costs_an_event_nothing_and_is_told_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    job = _make_event_job(_init_repo(tmp_path))
    client = _LaunchClient()
    history_path, tick = _polled(job, tmp_path, monkeypatch, client, events=[7])
    _every_5_minutes(tick, hours=(0, 12))
    assert client.launches == 14
    [(title, body, _)] = client.notifications
    assert title == f"herdr-routines: {job.name} failed"
    event = f"evt-pr-7-{EVENT_LABEL}"
    assert f"event {event}: agent_start_failed, no agent started" in (body or "")

    client.broken = False
    _every_5_minutes(tick, hours=(12, 13))

    assert _started_attempts(history_path, job) == [0]
    assert _given_up(history_path, job) == []


def test_a_run_a_person_asked_for_brings_back_a_stopped_event(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It finds the event only because a stopped one stays out of the watermark."""
    job = _make_event_job(_init_repo(tmp_path))
    client = _LaunchClient(fails=(7,))
    history_path, tick = _polled(job, tmp_path, monkeypatch, client, events=[7])
    _every_5_minutes(tick, hours=(0, 24))
    assert client.launches == 24
    sent = len(client.notifications)

    _by_hand(job, history_path, client, hour=24.01)
    assert client.launches == 25
    assert len(client.notifications) == sent + 1
    _every_5_minutes(tick, hours=(24.1, 26))
    assert client.launches == 25
    assert len(client.notifications) == sent + 1
    assert len(_given_up(history_path, job)) == 1

    client.broken = False
    _by_hand(job, history_path, client, hour=26.01)
    assert _started_attempts(history_path, job) == [0]
    tick(26 * 60 + 5)

    assert _started_attempts(history_path, job) == [0, 1]


def test_an_event_that_failed_launches_had_spent_comes_back_and_is_reported_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The rows on disk from before failed launches stopped counting."""
    job = _make_event_job(_init_repo(tmp_path))
    client = _LaunchClient(fails=(7,))
    client.broken = False
    history_path, tick = _polled(job, tmp_path, monkeypatch, client, events=[7])
    for hour, state, reason in (
        (1, "failed", "agent_start_failed"),
        (2, "failed", "agent_start_failed"),
        (3, "failed", "agent_start_failed"),
        (4, "skipped", "max_attempts_exceeded"),
    ):
        append(
            history_path,
            HistoryRecord(
                ts=datetime(2026, 10, 13, hour, tzinfo=UTC),
                job=job.name,
                state=cast(Any, state),
                run_id=f"old-{hour}",
                extra=HistoryExtra(
                    event_id=f"evt-pr-7-{EVENT_LABEL}",
                    event_number=7,
                    reason=cast(Any, reason),
                ),
            ),
        )

    _every_5_minutes(tick, hours=(0, 1))

    assert _dispatched_numbers(client) == [7, 7, 7]
    assert _out_of_attempts(history_path, job) == [7, 7]  # the old one, and one new
    told = [b for _, b, _ in client.notifications if "max_attempts" in (b or "")]
    assert len(told) == 1


def test_a_killed_worker_costs_an_attempt_after_a_launch_that_cost_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    job = _make_event_job(_init_repo(tmp_path), max_attempts_per_target=1)
    client = _LaunchClient(kills=(7,))
    history_path, tick = _polled(job, tmp_path, monkeypatch, client, events=[7])
    tick(5)
    assert client.launches == 1

    client.broken = False
    _every_5_minutes(tick, hours=(0.1, 4))

    assert client.launches == 2
    assert _dispatched_numbers(client) == [7]
    assert _out_of_attempts(history_path, job) == [7]


def test_a_worker_killed_after_a_failed_launch_leaves_its_event_in_its_place(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its `running` row says that an agent may have started, so the launch is forgotten."""
    job = _make_event_job(_init_repo(tmp_path), max_workers_per_tick=1)
    client = _LaunchClient(kills=(7,))
    _, tick = _polled(job, tmp_path, monkeypatch, client, events=[7])
    tick(5)
    client.broken = False
    tick(60)
    assert _dispatched_numbers(client) == [7]
    client.kills = ()
    gh = ScriptedEventGh([7, 8])
    patch_dispatch(monkeypatch, "RealGhClient", lambda: gh)

    for minute in (80, 85, 90):
        tick(minute)

    assert _dispatched_numbers(client) == [7, 7, 8]
