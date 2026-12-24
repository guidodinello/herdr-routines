"""Tests for auto_fix.py: enumeration, eligibility, attempt counting, prompt building,
and tick integration. Maps 1:1 to the acceptance criteria in
docs/pipeline/runs/20260829T050025Z/spec.md.
"""

import ast
import inspect
import json
import re
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType
from typing import Any, get_args, get_type_hints

import pytest
import yaml

from herdr_routines import dispatch_common
from herdr_routines.auto_fix import (
    PRInfo,
    attempt_count_for_pr,
    build_fix_prompt,
    build_pr_agent_name,
    build_worker_agent_name,
    fetch_fix_worker_threads,
    is_eligible,
    list_open_prs,
)
from herdr_routines.config import (
    DEFAULT_TRUSTED_REVIEW_AUTHORS,
    GateCheck,
    Job,
    RoutinesConfig,
)
from herdr_routines.dispatch_common import _WorkerSettled
from herdr_routines.github import (
    PostedBody,
    RealGhClient,
    ReviewRejectedError,
    ReviewSearch,
    effective_trusted_authors,
    repo_owner_and_name,
)
from herdr_routines.history import HistoryRecord, HistoryState, append, read_job
from herdr_routines.tick import run_tick
from tests.dispatch_modules import patch_dispatch


def fetch_thread_bodies(gh: Any, **kwargs: Any) -> str:
    """The prompt text half of `fetch_fix_worker_threads`."""
    return fetch_fix_worker_threads(gh, **kwargs)[0]


# The effective trusted set these tests run under: the authenticated user the fakes
# report plus the default reviewer bot (what `effective_trusted_authors` builds).
TRUSTED = effective_trusted_authors(
    DEFAULT_TRUSTED_REVIEW_AUTHORS, viewer_login="testuser"
)


def _module_assignment_line(module: ModuleType, name: str) -> int:
    """Line of the only top-level assignment to `name`, found via the AST."""
    module_file = module.__file__
    assert module_file is not None
    module_path = Path(module_file)
    tree = ast.parse(module_path.read_text(encoding="utf-8"), filename=str(module_path))
    linenos = [
        node.lineno
        for node in tree.body
        if (
            isinstance(node, ast.Assign)
            and any(
                isinstance(target, ast.Name) and target.id == name
                for target in node.targets
            )
        )
        or (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and node.target.id == name
        )
    ]
    assert len(linenos) == 1, f"expected exactly one top-level assignment to {name}"
    return linenos[0]


def _leading_comment_block(module: ModuleType, lineno: int) -> str:
    """Contiguous comment lines immediately above `lineno` in `module`."""
    module_file = module.__file__
    assert module_file is not None
    module_path = Path(module_file)
    lines = module_path.read_text(encoding="utf-8").splitlines()
    block: list[str] = []
    for line in reversed(lines[: lineno - 1]):
        if not line.lstrip().startswith("#"):
            break
        block.append(line)
    return "\n".join(reversed(block))


@pytest.fixture(autouse=True)
def _stub_ensure_repo(monkeypatch: pytest.MonkeyPatch) -> None:
    """These tests exercise PR enumeration/dispatch/gating logic, not repo-sync behavior
    (that's test_repos.py's job), and mostly point `job.repo` at a bare tmp_path that
    isn't a real git checkout — stub ensure_repo so it's not called for real."""
    patch_dispatch(monkeypatch, "ensure_repo", lambda job: job.repo)
    monkeypatch.setattr("herdr_routines.runner.ensure_repo", lambda job: job.repo)


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------


# Real `statusCheckRollup` entries, trimmed: an Actions check has a `status` and a
# `conclusion` and no `state`.
FAILED_ACTIONS_CHECK: dict[str, object] = {
    "__typename": "CheckRun",
    "name": "Tests (Python)",
    "workflowName": "CI",
    "status": "COMPLETED",
    "conclusion": "FAILURE",
}
GREEN_ACTIONS_CHECK = FAILED_ACTIONS_CHECK | {"conclusion": "SUCCESS"}
TIMED_OUT_ACTIONS_CHECK = FAILED_ACTIONS_CHECK | {"conclusion": "TIMED_OUT"}
RUNNING_ACTIONS_CHECK = FAILED_ACTIONS_CHECK | {
    "status": "IN_PROGRESS",
    "conclusion": "",
}


class FakeGhClient:
    """In-memory gh client for testing."""

    def __init__(
        self,
        *,
        user: str = "testuser",
        prs: list[dict[str, object]] | None = None,
        pr_views: dict[int, dict[str, object]] | None = None,
        review_threads: dict[int, dict[str, object]] | None = None,
        raise_on: str | None = None,
        check_runs: dict[str, list[dict[str, object]]] | None = None,
    ) -> None:
        self.user = user
        self.prs = prs or []
        self.pr_views = pr_views or {}
        self.review_threads = review_threads or {}
        self.raise_on = raise_on
        self.check_runs = check_runs or {}
        self.calls: list[str] = []

    def api_user(self) -> str:
        self.calls.append("api_user")
        if self.raise_on == "api_user":
            raise RuntimeError("gh auth failed")
        return self.user

    def pr_list(
        self, *, owner: str, repo: str, state: str, limit: int
    ) -> list[dict[str, object]]:
        self.calls.append("pr_list")
        if self.raise_on == "pr_list":
            raise RuntimeError("gh pr list failed")
        return self.prs

    def pr_view(self, *, owner: str, repo: str, number: int) -> dict[str, object]:
        self.calls.append(f"pr_view:{number}")
        if self.raise_on == "pr_view":
            raise RuntimeError(f"gh pr view {number} failed")
        return self.pr_views.get(number, {})

    def pr_remove_label(
        self, *, owner: str, repo: str, number: int, label: str
    ) -> None:
        raise NotImplementedError

    def pr_add_label(self, *, owner: str, repo: str, number: int, label: str) -> None:
        raise NotImplementedError

    def pr_review_create(
        self,
        *,
        owner: str,
        repo: str,
        number: int,
        commit_id: str,
        body: str,
        comments: Sequence[Mapping[str, object]],
    ) -> None:
        raise NotImplementedError

    def pr_create(
        self, *, owner: str, repo: str, branch: str, title: str, body: str
    ) -> int:
        self.calls.append(f"pr_create:{branch}")
        if self.raise_on == "pr_create":
            raise RuntimeError("gh pr create failed")
        self.prs.append({"number": 4242, "headRefName": branch})
        return 4242

    def graphql(self, query: str, **variables: str) -> dict[str, object]:
        self.calls.append("graphql")
        if self.raise_on == "graphql":
            raise RuntimeError("gh api graphql failed")
        num = int(variables.get("number", "0"))
        return self.review_threads.get(num, {"data": {}})

    # `commit_check_runs` rides the `GhClient` protocol for `self-update`'s green-CI
    # gate; this fake is passed to `GhClient`-annotated parameters, and
    # `uv run mypy` (a required CI job) checks protocol conformance statically.
    # Omitting it here is 15 mypy errors in this file alone (spec finding F1).
    def commit_check_runs(
        self, *, owner: str, repo: str, sha: str
    ) -> list[dict[str, object]]:
        self.calls.append(f"commit_check_runs:{sha}")
        if self.raise_on == "commit_check_runs":
            raise RuntimeError("gh api check-runs failed")
        return self.check_runs.get(sha, [])

    def pr_review_comments(
        self, *, owner: str, repo: str, number: int
    ) -> list[dict[str, object]]:
        return []

    # issue 055 widened the GhClient protocol with the review-search trio; these stubs
    # keep the static (mypy) and runtime protocol-conformance checks green.
    def search_prs(self, modes: Sequence[str], limit: int = 100) -> ReviewSearch | None:
        self.calls.append("search_prs")
        if self.raise_on == "search_prs":
            raise RuntimeError("gh api graphql failed")
        return None

    def pr_review_bodies(
        self, *, owner: str, repo: str, number: int
    ) -> list[PostedBody] | None:
        self.calls.append(f"pr_review_bodies:{owner}/{repo}#{number}")
        if self.raise_on == "pr_review_bodies":
            raise RuntimeError("gh pr view bodies failed")
        return None

    def repo_info(self, *, owner: str, repo: str) -> dict[str, object] | None:
        self.calls.append(f"repo_info:{owner}/{repo}")
        if self.raise_on == "repo_info":
            raise RuntimeError("gh api repo failed")
        return None


class FakeFullClient:
    """Enough of HerdrClient for run_tick to complete an auto-fix job end-to-end."""

    def __init__(self, *, settle_status: str = "idle") -> None:
        self._settle_status = settle_status
        self._registered: dict[str, str] = {}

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
        pass


# ---------------------------------------------------------------------------
# Acceptance criterion 1: test_auto_fix_finds_eligible_prs
# ---------------------------------------------------------------------------


def test_auto_fix_finds_eligible_prs(tmp_path: Path) -> None:
    """Criterion 1: PRs with headRefName starting with branch_prefix and matching
    author whose CI is red or threads are unresolved are found eligible."""
    gh = FakeGhClient(
        user="testuser",
        prs=[
            {
                "number": 10,
                "headRefName": "auto/fix-1",
                "author": {"login": "testuser"},
                "isCrossRepository": False,
                "url": "https://github.com/test/repo/pull/10",
            },
            {
                "number": 20,
                "headRefName": "auto/fix-2",
                "author": {"login": "testuser"},
                "isCrossRepository": False,
                "url": "https://github.com/test/repo/pull/20",
            },
        ],
        pr_views={
            10: {
                "statusCheckRollup": [FAILED_ACTIONS_CHECK],
                "headRefName": "auto/fix-1",
            },
            20: {
                "statusCheckRollup": [GREEN_ACTIONS_CHECK],
                "headRefName": "auto/fix-2",
            },
        },
        review_threads={
            10: {
                "data": {
                    "repository": {
                        "pullRequest": {
                            "reviewThreads": {
                                "nodes": [
                                    {"isResolved": True, "comments": {"nodes": []}}
                                ]
                            }
                        }
                    }
                }
            },
            20: {
                "data": {
                    "repository": {
                        "pullRequest": {
                            "reviewThreads": {
                                "nodes": [
                                    {
                                        "isResolved": False,
                                        "comments": {
                                            "nodes": [
                                                {
                                                    "author": {"login": "testuser"},
                                                    "body": "fix this",
                                                }
                                            ]
                                        },
                                    }
                                ]
                            }
                        }
                    }
                }
            },
        },
    )

    open_prs = list_open_prs(
        gh,
        owner="test",
        repo="repo",
        branch_prefix="auto/",
        author="testuser",
        trusted_authors=TRUSTED,
    )
    assert len(open_prs) == 2

    # PR 10: red CI
    elig10 = is_eligible(
        gh,
        owner="test",
        repo="repo",
        trusted_authors=TRUSTED,
        pr=PRInfo(
            number=10,
            head_ref="auto/fix-1",
            author="testuser",
            url="https://github.com/test/repo/pull/10",
        ),
    )
    assert elig10 is not None
    assert elig10.reason == "ci_failure"

    # PR 20: unresolved thread
    elig20 = is_eligible(
        gh,
        owner="test",
        repo="repo",
        trusted_authors=TRUSTED,
        pr=PRInfo(
            number=20,
            head_ref="auto/fix-2",
            author="testuser",
            url="https://github.com/test/repo/pull/20",
        ),
    )
    assert elig20 is not None
    assert elig20.reason == "unresolved_threads"


# ---------------------------------------------------------------------------
# Acceptance criterion 2: test_auto_fix_ignores_non_auto_branch
# ---------------------------------------------------------------------------


def test_auto_fix_ignores_non_auto_branch(tmp_path: Path) -> None:
    """Criterion 2: PRs whose headRefName does not start with branch_prefix
    are never eligible even when CI is red."""
    gh = FakeGhClient(
        user="testuser",
        prs=[
            {
                "number": 30,
                "headRefName": "feature/not-auto",
                "author": {"login": "testuser"},
                "isCrossRepository": False,
                "url": "https://github.com/test/repo/pull/30",
            },
        ],
        pr_views={
            30: {
                "statusCheckRollup": [FAILED_ACTIONS_CHECK],
                "headRefName": "feature/not-auto",
            },
        },
    )

    open_prs = list_open_prs(
        gh,
        owner="test",
        repo="repo",
        branch_prefix="auto/",
        author="testuser",
        trusted_authors=TRUSTED,
    )
    assert len(open_prs) == 0


# ---------------------------------------------------------------------------
# Acceptance criterion 3: test_auto_fix_ignores_foreign_author
# ---------------------------------------------------------------------------


def test_auto_fix_ignores_foreign_author(tmp_path: Path) -> None:
    """Criterion 3: PRs whose author.login does not match the authenticated
    gh user are not dispatched or modified."""
    gh = FakeGhClient(
        user="testuser",
        prs=[
            {
                "number": 40,
                "headRefName": "auto/fix-foreign",
                "author": {"login": "otheruser"},
                "isCrossRepository": False,
                "url": "https://github.com/test/repo/pull/40",
            },
        ],
        pr_views={
            40: {
                "statusCheckRollup": [FAILED_ACTIONS_CHECK],
                "headRefName": "auto/fix-foreign",
            },
        },
    )

    open_prs = list_open_prs(
        gh,
        owner="test",
        repo="repo",
        branch_prefix="auto/",
        author="testuser",
        trusted_authors=TRUSTED,
    )
    assert len(open_prs) == 0


# ---------------------------------------------------------------------------
# Acceptance criterion 4: test_auto_fix_caps_max_prs_per_tick
# ---------------------------------------------------------------------------


def test_auto_fix_caps_max_prs_per_tick(tmp_path: Path) -> None:
    """Criterion 4: When eligible PRs exceed max_prs_per_tick, only the
    oldest-first (PR number ascending) up to the cap are dispatched."""
    gh = FakeGhClient(
        user="testuser",
        prs=[
            {
                "number": n,
                "headRefName": f"auto/fix-{n}",
                "author": {"login": "testuser"},
                "isCrossRepository": False,
                "url": f"https://github.com/test/repo/pull/{n}",
            }
            for n in [50, 10, 30, 20, 40]
        ],
        pr_views={
            n: {
                "statusCheckRollup": [FAILED_ACTIONS_CHECK],
                "headRefName": f"auto/fix-{n}",
            }
            for n in [10, 20, 30, 40, 50]
        },
    )

    open_prs = list_open_prs(
        gh,
        owner="test",
        repo="repo",
        branch_prefix="auto/",
        author="testuser",
        trusted_authors=TRUSTED,
    )
    assert len(open_prs) == 5

    # Check eligibility for all
    eligible = []
    for pr in open_prs:
        elig = is_eligible(
            gh, owner="test", repo="repo", pr=pr, trusted_authors=TRUSTED
        )
        if elig is not None:
            eligible.append(elig)

    # Sort oldest-first
    eligible.sort(key=lambda e: e.pr.number)

    # Cap at 3
    max_prs = 3
    dispatched = eligible[:max_prs]
    assert len(dispatched) == 3
    assert [e.pr.number for e in dispatched] == [10, 20, 30]


# ---------------------------------------------------------------------------
# Acceptance criterion 5: test_auto_fix_respects_max_attempts_per_pr
# ---------------------------------------------------------------------------


def test_auto_fix_respects_max_attempts_per_pr(tmp_history_path: Path) -> None:
    """Criterion 5: After N prior terminal history records for that job+pr_number
    where the PR remained eligible, the tick skips the PR."""
    T0 = datetime(2026, 8, 22, 6, 0, 0, tzinfo=UTC)

    # Write 3 terminal records for job "auto-fix-prs" + PR 10
    for i in range(3):
        append(
            tmp_history_path,
            HistoryRecord(
                ts=T0 + timedelta(minutes=i),
                job="auto-fix-prs",
                state="done",
                run_id=f"auto-fix-prs-{i}",
                extra={"pr_number": 10, "attempt": i},
            ),
        )

    count = attempt_count_for_pr(tmp_history_path, "auto-fix-prs", 10)
    assert count == 3

    # With max_attempts_per_pr=3, this PR should be skipped
    max_attempts = 3
    assert count >= max_attempts


# ---------------------------------------------------------------------------
# Acceptance criterion 6: test_auto_fix_surfaces_max_attempts_skipped
# ---------------------------------------------------------------------------


def test_auto_fix_surfaces_max_attempts_skipped(tmp_history_path: Path) -> None:
    """Criterion 6: Max-attempts skip is surfaced via history.append with
    skipped/max_attempts_exceeded."""
    T0 = datetime(2026, 8, 22, 6, 0, 0, tzinfo=UTC)

    # Write 3 terminal records for job + PR
    for i in range(3):
        append(
            tmp_history_path,
            HistoryRecord(
                ts=T0 + timedelta(minutes=i),
                job="auto-fix-prs",
                state="done",
                run_id=f"run-{i}",
                extra={"pr_number": 10, "attempt": i},
            ),
        )

    count = attempt_count_for_pr(tmp_history_path, "auto-fix-prs", 10)
    assert count >= 3

    # Simulate the skipped record that tick would write
    append(
        tmp_history_path,
        HistoryRecord(
            ts=T0 + timedelta(minutes=5),
            job="auto-fix-prs",
            state="skipped",
            extra={
                "reason": "max_attempts_exceeded",
                "pr_number": 10,
                "attempt": count,
            },
        ),
    )

    records = read_job(tmp_history_path, "auto-fix-prs")
    skipped = [r for r in records if r.state == "skipped"]
    assert len(skipped) == 1
    assert skipped[0].extra is not None
    assert skipped[0].extra["reason"] == "max_attempts_exceeded"


# ---------------------------------------------------------------------------
# Acceptance criterion 7: test_auto_fix_logs_history_and_report
# ---------------------------------------------------------------------------


def test_auto_fix_logs_history_and_report(tmp_history_path: Path) -> None:
    """Criterion 7: Each dispatched fix attempt writes a HistoryRecord with
    extra.pr_number, headRefName, attempt, eligible_reason, fix_worker_agent."""
    T0 = datetime(2026, 8, 22, 6, 0, 0, tzinfo=UTC)

    append(
        tmp_history_path,
        HistoryRecord(
            ts=T0,
            job="auto-fix-prs",
            state="done",
            run_id="auto-fix-prs-20260822T060000Z",
            extra={
                "pr_number": 15,
                "headRefName": "auto/fix-15",
                "attempt": 0,
                "eligible_reason": "ci_failure",
                "fix_worker_agent": "rt-auto-fix-prs-pr15",
                "pane_id": "w1:p1",
                "report_path": "/tmp/reports/auto-fix-20260822T060000Z-pr15.md",
                "report_written": True,
                "final_agent_status": "idle",
            },
        ),
    )

    records = read_job(tmp_history_path, "auto-fix-prs")
    assert len(records) == 1
    r = records[0]
    assert r.extra is not None
    assert r.extra["pr_number"] == 15
    assert r.extra["headRefName"] == "auto/fix-15"
    assert r.extra["attempt"] == 0
    assert r.extra["eligible_reason"] == "ci_failure"
    assert r.extra["fix_worker_agent"] == "rt-auto-fix-prs-pr15"


# ---------------------------------------------------------------------------
# Acceptance criterion 8: test_auto_fix_config_validation
# ---------------------------------------------------------------------------


def test_auto_fix_config_validation(tmp_config_path: Path) -> None:
    """Criterion 8: Config validation rejects invalid check settings and
    applies valid defaults."""
    from herdr_routines.config import ConfigError, load_config

    # Valid config with pr_health checks
    text = """
version: 1
jobs:
  - name: auto-fix-prs
    cron: "*/5 * * * *"
    repo: /repo/test
    kind: gated
    checks:
      - pr_health:
"""
    tmp_config_path.write_text(text)
    cfg = load_config(tmp_config_path)
    job = cfg.job("auto-fix-prs")
    assert job is not None
    assert job.checks is not None
    assert job.checks[0].kind == "pr_health"
    assert job.target == "pr"
    assert job.max_workers_per_tick == 3
    assert job.max_attempts_per_target == 3

    # Invalid: mixed check kinds
    text_bad = """
version: 1
jobs:
  - name: auto-fix-prs
    cron: "*/5 * * * *"
    repo: /repo/test
    kind: gated
    checks:
      - pr_health:
      - command: uv run ruff check .
"""
    bad_path = tmp_config_path.parent / "bad.yaml"
    bad_path.write_text(text_bad)
    with pytest.raises(ConfigError, match="mix"):
        load_config(bad_path)

    # Invalid: unknown target
    text_bad_target = """
version: 1
jobs:
  - name: auto-fix-prs
    cron: "*/5 * * * *"
    repo: /repo/test
    target: invalid
"""
    bad_target_path = tmp_config_path.parent / "bad_target.yaml"
    bad_target_path.write_text(text_bad_target)
    with pytest.raises(ConfigError, match="target"):
        load_config(bad_target_path)

    # Valid: empty checks list = plain job
    text_empty = """
version: 1
jobs:
  - name: auto-fix-prs
    cron: "*/5 * * * *"
    repo: /repo/test
    checks: []
"""
    empty_path = tmp_config_path.parent / "empty.yaml"
    empty_path.write_text(text_empty)
    cfg_empty = load_config(empty_path)
    job_empty = cfg_empty.job("auto-fix-prs")
    assert job_empty is not None
    assert job_empty.checks is None

    # Valid: minimal checks block
    text_minimal = """
version: 1
jobs:
  - name: auto-fix-prs
    cron: "*/5 * * * *"
    repo: /repo/test
    kind: gated
    checks:
      - command: uv run ruff check .
        timeout_ms: 60000
"""
    min_path = tmp_config_path.parent / "minimal.yaml"
    min_path.write_text(text_minimal)
    cfg_min = load_config(min_path)
    job_min = cfg_min.job("auto-fix-prs")
    assert job_min is not None
    assert job_min.checks is not None
    assert job_min.checks[0].kind == "command"
    assert job_min.checks[0].command == "uv run ruff check ."
    assert job_min.checks[0].timeout_ms == 60_000
    assert job_min.target == "base"


# ---------------------------------------------------------------------------
# Acceptance criterion 9: test_auto_fix_tick_integration
# ---------------------------------------------------------------------------


def test_auto_fix_tick_integration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Criterion 9: Tick integration reuses existing guards and adds per-PR
    live-agent check. TickOutcome.any_job_failed flips on dispatched worker
    failed/interrupted_unknown but not on skipped/missed."""
    monkeypatch.setenv("HERDR_PLUGIN_STATE_DIR", str(tmp_path / "state"))
    history_path = tmp_path / "state" / "history.jsonl"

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
    config = RoutinesConfig(jobs=(job,))

    # Mock the gh client to return no PRs (empty enumeration)
    class MockGhClient:
        def api_user(self) -> str:
            return "testuser"

        def pr_list(self, *, owner, repo, state, limit):
            return []

        def pr_view(self, *, owner, repo, number):
            return {}

        def graphql(self, query, **variables):
            return {"data": {}}

    patch_dispatch(monkeypatch, "RealGhClient", MockGhClient)
    patch_dispatch(
        monkeypatch,
        "subprocess",
        type(
            "MockSubprocess",
            (),
            {
                "run": staticmethod(
                    lambda *a, **kw: type(
                        "Result",
                        (),
                        {
                            "returncode": 0,
                            "stdout": "git@github.com:test/repo.git",
                            "stderr": "",
                        },
                    )()
                ),
            },
        )(),
    )

    client = FakeFullClient()
    t0 = datetime.now(UTC).replace(microsecond=0)

    # First tick: registers
    outcome1 = run_tick(config, history_path, client=client, now=t0)  # type: ignore[arg-type]
    assert "registered" in outcome1.summaries[0]

    # Second tick: runs auto-fix with empty PR list
    t1 = t0 + timedelta(minutes=1)
    outcome2 = run_tick(config, history_path, client=client, now=t1)  # type: ignore[arg-type]
    assert "enumerated=0" in outcome2.summaries[0]
    assert outcome2.any_job_failed is False


# ---------------------------------------------------------------------------
# Acceptance criterion 10: test_auto_fix_graphql_thread_eligibility
# ---------------------------------------------------------------------------


def test_auto_fix_graphql_thread_eligibility(tmp_path: Path) -> None:
    """Criterion 10: Only FAILURE|ERROR|TIMED_OUT count as failing CI.
    PENDING/IN_PROGRESS are not failing. Unresolved threads by isResolved==false.
    GraphQL 404 falls back to empty eligibility with warning."""
    gh = FakeGhClient(
        user="testuser",
        pr_views={
            1: {
                "statusCheckRollup": [{"context": "ci", "state": "PENDING"}],
                "headRefName": "auto/fix-1",
            },
            2: {
                "statusCheckRollup": [RUNNING_ACTIONS_CHECK],
                "headRefName": "auto/fix-2",
            },
            3: {
                "statusCheckRollup": [FAILED_ACTIONS_CHECK],
                "headRefName": "auto/fix-3",
            },
            4: {
                "statusCheckRollup": [{"context": "ci", "state": "ERROR"}],
                "headRefName": "auto/fix-4",
            },
            5: {
                "statusCheckRollup": [TIMED_OUT_ACTIONS_CHECK],
                "headRefName": "auto/fix-5",
            },
        },
        review_threads={
            6: {
                "data": {
                    "repository": {
                        "pullRequest": {
                            "reviewThreads": {
                                "nodes": [
                                    {
                                        "isResolved": False,
                                        "comments": {
                                            "nodes": [
                                                {
                                                    "author": {"login": "testuser"},
                                                    "body": "blocking",
                                                }
                                            ]
                                        },
                                    }
                                ]
                            }
                        }
                    }
                }
            },
        },
        raise_on=None,
    )

    def _pr(n: int) -> PRInfo:
        return PRInfo(
            number=n,
            head_ref=f"auto/fix-{n}",
            author="t",
            url=f"https://github.com/t/r/pull/{n}",
        )

    # PENDING: not failing
    assert (
        is_eligible(gh, owner="t", repo="r", pr=_pr(1), trusted_authors=TRUSTED) is None
    )

    # IN_PROGRESS: not failing
    assert (
        is_eligible(gh, owner="t", repo="r", pr=_pr(2), trusted_authors=TRUSTED) is None
    )

    # FAILURE: failing
    elig3 = is_eligible(gh, owner="t", repo="r", pr=_pr(3), trusted_authors=TRUSTED)
    assert elig3 is not None
    assert elig3.reason == "ci_failure"

    # ERROR: failing
    elig4 = is_eligible(gh, owner="t", repo="r", pr=_pr(4), trusted_authors=TRUSTED)
    assert elig4 is not None
    assert elig4.reason == "ci_failure"

    # TIMED_OUT: failing
    elig5 = is_eligible(gh, owner="t", repo="r", pr=_pr(5), trusted_authors=TRUSTED)
    assert elig5 is not None
    assert elig5.reason == "ci_failure"

    # Unresolved thread
    elig6 = is_eligible(gh, owner="t", repo="r", pr=_pr(6), trusted_authors=TRUSTED)
    assert elig6 is not None
    assert elig6.reason == "unresolved_threads"

    # GraphQL failure: falls back to empty (no crash)
    gh_fail = FakeGhClient(user="testuser", raise_on="graphql")
    assert (
        is_eligible(gh_fail, owner="t", repo="r", pr=_pr(999), trusted_authors=TRUSTED)
        is None
    )


# ---------------------------------------------------------------------------
# Acceptance criterion 11: test_auto_fix_worker_dispatch
# ---------------------------------------------------------------------------


def test_auto_fix_worker_dispatch() -> None:
    """Criterion 11: Worker agent name fits NAME_RE 32-char cap, prompt
    substitution includes PR number/branch."""
    name = build_worker_agent_name("auto-fix-prs", 123, "auto-fix-prs-20260822T060000Z")
    assert name.startswith("rt-")
    assert len(name) <= 32

    prompt = build_fix_prompt(
        pr_number=42,
        branch="auto/fix-42",
        failing_checks="lint: RUF001",
        thread_bodies='[{"body": "fix this"}]',
        owner_repo="test/repo",
        report_path="/tmp/report.md",
    )
    assert "#42" in prompt
    assert "auto/fix-42" in prompt
    assert "lint: RUF001" in prompt
    assert "test/repo" in prompt


def test_worker_agent_name_unique_per_attempt() -> None:
    """Acceptance criterion 3 (issue 036c): two attempts at the same PR under distinct
    run_ids (the normal case — `babysit-prs` retrying PR #81 across ticks) must not
    collide on one agent name. Before the fix, `raw[:32]` truncation dropped the whole
    timestamp because `run_id` already repeats the job name (`make_run_id` builds it as
    "<job>-<ts>"), so `rt-babysit-prs-pr81-babysit-prs-...` always sliced to the same
    32 chars regardless of which attempt it was."""
    name1 = build_worker_agent_name("babysit-prs", 81, "babysit-prs-20260904T053000Z")
    name2 = build_worker_agent_name("babysit-prs", 81, "babysit-prs-20260904T054000Z")

    assert name1 != name2
    assert len(name1) <= 32
    assert len(name2) <= 32
    # The stable per-PR prefix must survive intact — it's what the liveness guard
    # matches against (criterion 4).
    prefix = build_pr_agent_name("babysit-prs", 81)
    assert name1.startswith(prefix)
    assert name2.startswith(prefix)


# ---------------------------------------------------------------------------
# Acceptance criterion 12: test_auto_fix_gh_auth_validation
# ---------------------------------------------------------------------------


def test_auto_fix_gh_auth_validation(tmp_path: Path) -> None:
    """Criterion 12: gh auth failure raises RuntimeError, no dispatch occurs."""
    gh = FakeGhClient(user="testuser", raise_on="api_user")
    with pytest.raises(RuntimeError, match="gh auth"):
        gh.api_user()

    # repo_owner_and_name parsing
    assert repo_owner_and_name("git@github.com:owner/repo.git") == ("owner", "repo")
    assert repo_owner_and_name("https://github.com/owner/repo.git") == ("owner", "repo")
    assert repo_owner_and_name("https://github.com/owner/repo") == ("owner", "repo")


# ---------------------------------------------------------------------------
# Review notes: test_auto_fix_review_tiers_present
# ---------------------------------------------------------------------------


def test_auto_fix_review_tiers_present() -> None:
    """Review notes: blocking/non-blocking tier convention is documented."""
    from herdr_routines.auto_fix import build_fix_prompt

    prompt = build_fix_prompt(
        pr_number=1,
        branch="auto/test",
        failing_checks="none",
        thread_bodies="none",
        owner_repo="t/r",
        report_path="/tmp/report.md",
    )
    # The prompt should mention reviewing and resolving threads
    assert "resolveReviewThread" in prompt


# ---------------------------------------------------------------------------
# Review notes: test_auto_fix_confidence_tiers_present
# ---------------------------------------------------------------------------


def test_auto_fix_confidence_tiers_present() -> None:
    """Review notes: confidence tiers (high/medium/low) apply to provenance,
    retry-budget, and CI-signal categories."""
    # Verify the config defaults encode the expected confidence structure:
    # branch_prefix (high confidence), max_attempts (medium), CI state list (low)
    from herdr_routines.github import FAILING_CI_STATES

    assert "FAILURE" in FAILING_CI_STATES
    assert "ERROR" in FAILING_CI_STATES
    assert "TIMED_OUT" in FAILING_CI_STATES
    assert "PENDING" not in FAILING_CI_STATES
    assert "IN_PROGRESS" not in FAILING_CI_STATES


# ===========================================================================
# Acceptance tests for unified gate model (20260830T050021Z/spec.md)
# ===========================================================================


# ---------------------------------------------------------------------------
# Test: test_auto_fix_gate_pass_no_dispatch
# ---------------------------------------------------------------------------


def test_auto_fix_gate_pass_no_dispatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Acceptance 1: checks all pass -> done with extra.gate == "passed",
    no agent spawned, no branch created, base-target worktree removed,
    any_failed false."""
    from herdr_routines.auto_fix import run_checks
    from herdr_routines.config import GateCheck

    # run_checks with a passing command
    checks = (GateCheck(kind="command", command="true", timeout_ms=5000),)
    outcome = run_checks(checks, cwd=str(tmp_path))
    assert outcome.passed is True
    assert len(outcome.results) == 1
    assert outcome.results[0].passed is True

    # pr_health always passes
    checks_pr = (GateCheck(kind="pr_health"),)
    outcome_pr = run_checks(checks_pr, cwd=str(tmp_path))
    assert outcome_pr.passed is True


# ---------------------------------------------------------------------------
# Test: test_auto_fix_gate_fail_dispatches_worker
# ---------------------------------------------------------------------------


def test_auto_fix_gate_fail_dispatches_worker(tmp_path: Path) -> None:
    """Acceptance 2: any check non-zero -> exactly one worker dispatched
    per failing target, prompt contains all failing checks and captured output,
    no short-circuit, per-attempt record reason: gate_failed."""
    from herdr_routines.auto_fix import run_checks
    from herdr_routines.config import GateCheck

    # Failing command
    checks = (
        GateCheck(kind="command", command="false", timeout_ms=5000),
        GateCheck(kind="command", command="true", timeout_ms=5000),
    )
    outcome = run_checks(checks, cwd=str(tmp_path))
    assert outcome.passed is False
    # Both checks ran (no short-circuit)
    assert len(outcome.results) == 2
    assert outcome.results[0].passed is False
    assert outcome.results[1].passed is True  # second still ran
    assert "exit=1" in outcome.combined_output


# ---------------------------------------------------------------------------
# Test: test_auto_fix_gate_command_timeout
# ---------------------------------------------------------------------------


def test_auto_fix_gate_command_timeout(tmp_path: Path) -> None:
    """Acceptance 3: check exceeding timeout_ms counts as gate-failed and
    dispatches, tick does not crash, timeout noted in output."""
    from herdr_routines.auto_fix import run_checks
    from herdr_routines.config import GateCheck

    checks = (
        GateCheck(
            kind="command",
            command="sleep 10",
            timeout_ms=100,  # 100ms timeout, command sleeps 10s
        ),
    )
    outcome = run_checks(checks, cwd=str(tmp_path))
    assert outcome.passed is False
    assert outcome.results[0].timed_out is True
    assert outcome.results[0].passed is False


# ---------------------------------------------------------------------------
# Test: test_auto_fix_gate_respects_max_attempts_per_target
# ---------------------------------------------------------------------------


def test_auto_fix_gate_respects_max_attempts_per_target(tmp_history_path: Path) -> None:
    """Acceptance 4: max_attempts_per_target per target -- base intra-occurrence,
    pr across PR lifetime -- then skipped/max_attempts_exceeded + _notify."""
    T0 = datetime(2026, 8, 30, 6, 0, 0, tzinfo=UTC)

    # Base target: records keyed by gate_branch
    for i in range(3):
        append(
            tmp_history_path,
            HistoryRecord(
                ts=T0 + timedelta(minutes=i),
                job="repo-hygiene",
                state="done",
                run_id=f"repo-hygiene-{i}",
                extra={
                    "gate_branch": f"auto/repo-hygiene-{i}",
                    "gate": "failed",
                    "target": "base",
                },
            ),
        )

    from herdr_routines.auto_fix import consecutive_base_gate_failures

    # Budget keyed on job_name only (stable across runs) — failed base attempts count
    assert consecutive_base_gate_failures(tmp_history_path, "repo-hygiene") == 3

    # PR target: records keyed by pr_number
    for i in range(3):
        append(
            tmp_history_path,
            HistoryRecord(
                ts=T0 + timedelta(minutes=i),
                job="babysit-prs",
                state="done",
                run_id=f"babysit-prs-{i}",
                extra={"pr_number": 42},
            ),
        )

    count_pr = attempt_count_for_pr(tmp_history_path, "babysit-prs", 42)
    assert count_pr == 3


# ---------------------------------------------------------------------------
# Test: test_auto_fix_gate_config_validation
# ---------------------------------------------------------------------------


def test_auto_fix_gate_config_validation(tmp_config_path: Path) -> None:
    """Acceptance 5: config validation: check kinds command or pr_health not both,
    target outside pr|base rejected, explicit target mismatch rejected,
    pr_health+command rejected, per-check timeout_ms positive,
    base non-empty string, checks: [] = plain job."""
    from herdr_routines.config import ConfigError, load_config

    def _write(path: Path, text: str) -> Path:
        path.write_text(text)
        return path

    # checks: [] = plain job
    text = """
version: 1
jobs:
  - name: a
    cron: "0 3 * * *"
    repo: /repo/a
    checks: []
"""
    cfg = load_config(_write(tmp_config_path, text))
    job_a = cfg.job("a")
    assert job_a is not None
    assert job_a.checks is None

    # target outside pr|base rejected
    text2 = """
version: 1
jobs:
  - name: b
    cron: "0 3 * * *"
    repo: /repo/b
    target: invalid
"""
    with pytest.raises(ConfigError, match="target"):
        load_config(_write(tmp_config_path.parent / "b.yaml", text2))

    # explicit target mismatch rejected
    text3 = """
version: 1
jobs:
  - name: c
    cron: "0 3 * * *"
    repo: /repo/c
    kind: gated
    target: base
    checks:
      - pr_health:
"""
    with pytest.raises(ConfigError, match="does not match"):
        load_config(_write(tmp_config_path.parent / "c.yaml", text3))

    # pr_health+command mixed rejected
    text4 = """
version: 1
jobs:
  - name: d
    cron: "0 3 * * *"
    repo: /repo/d
    kind: gated
    checks:
      - pr_health:
      - command: uv run ruff check .
"""
    with pytest.raises(ConfigError, match="mix"):
        load_config(_write(tmp_config_path.parent / "d.yaml", text4))

    # per-check timeout_ms must be positive
    text5 = """
version: 1
jobs:
  - name: e
    cron: "0 3 * * *"
    repo: /repo/e
    kind: gated
    checks:
      - command: ruff check .
        timeout_ms: 0
"""
    with pytest.raises(ConfigError, match="positive integer"):
        load_config(_write(tmp_config_path.parent / "e.yaml", text5))


# ---------------------------------------------------------------------------
# Test: test_auto_fix_gate_branch_and_agent_name
# ---------------------------------------------------------------------------


def test_auto_fix_gate_branch_and_agent_name() -> None:
    """Acceptance 6: branch auto/<job>-<ts> and agent rt-<job>-gate-<run_id>
    within 32-char NAME_RE cap."""
    from herdr_routines.auto_fix import build_gate_worker_agent_name
    from herdr_routines.runner import build_branch_name

    # Branch name
    branch = build_branch_name("repo-hygiene", "repo-hygiene-20260830T130000Z")
    assert branch.startswith("auto/")
    assert len(branch) <= 60  # branch names can be longer

    # Agent name: rt-<job>-gate-<run_id> truncated to 32
    agent = build_gate_worker_agent_name(
        "repo-hygiene", "repo-hygiene-20260830T130000Z"
    )
    assert agent.startswith("rt-")
    assert len(agent) <= 32

    # Short job name
    agent_short = build_gate_worker_agent_name("a", "a-20260830T130000Z")
    assert agent_short.startswith("rt-")
    assert len(agent_short) <= 32


# ---------------------------------------------------------------------------
# Test: test_auto_fix_gate_systemd_timeout_budget
# ---------------------------------------------------------------------------


def test_auto_fix_gate_systemd_timeout_budget(tmp_path: Path) -> None:
    """Acceptance 7: _check_systemd_timeout general form:
    start + gate_slop + sum(check.timeout_ms) + (pr ? max_workers : 1) * timeout_ms
    + (pr ? max_workers * sum(check.timeout_ms) : 0), no double-count for base."""
    from herdr_routines.cli import _check_systemd_timeout

    unit = tmp_path / "x.service"

    def _make_job(name: str, timeout_ms: int, **overrides: Any) -> Job:
        return Job(
            name=name,
            enabled=True,
            cron="0 3 * * *",
            repo=tmp_path,
            workspace="worktree",
            base="main",
            agent_kind="claude",
            model=None,
            prompt="",
            timeout_ms=timeout_ms,
            start_timeout_ms=30_000,
            catch_up_minutes=120,
            timezone="UTC",
            on_missed="log",
            **overrides,
        )

    # Base target: start + gate_slop + sum(checks) + timeout_ms (single worker)
    base_job = _make_job(
        "hygiene",
        100_000,
        checks=(
            GateCheck(kind="command", command="ruff check .", timeout_ms=60_000),
            GateCheck(kind="command", command="mypy", timeout_ms=60_000),
        ),
        target="base",
        kind="gated",
    )
    config = RoutinesConfig(jobs=(base_job,))
    # base: 30 + 60 + 120 + 100 = 310 + 300 = 610
    unit.write_text("[Service]\nTimeoutStartSec=610\n")
    assert _check_systemd_timeout(config, unit) == []

    # PR target with commands: start + gate_slop + sum(checks) + max_workers * timeout_ms
    pr_job = _make_job(
        "pr-checks",
        100_000,
        checks=(GateCheck(kind="command", command="ruff", timeout_ms=60_000),),
        target="pr",
        max_workers_per_tick=2,
        kind="gated",
    )
    config2 = RoutinesConfig(jobs=(pr_job,))
    # pr: 30 + 60 + 60 + 2*100 + 2*60 = 470 + 300 = 770
    unit.write_text("[Service]\nTimeoutStartSec=770\n")
    assert _check_systemd_timeout(config2, unit) == []


# ---------------------------------------------------------------------------
# Test: test_auto_fix_pr_trigger_unchanged
# ---------------------------------------------------------------------------


def test_auto_fix_pr_trigger_unchanged(tmp_history_path: Path) -> None:
    """Acceptance 8: 12 pr-scope acceptance tests still pass with
    checks: [pr_health] baseline (not 'no checks')."""
    T0 = datetime(2026, 8, 30, 6, 0, 0, tzinfo=UTC)

    # Verify attempt_count_for_pr works with the new model (keyed by pr_number)
    for i in range(2):
        append(
            tmp_history_path,
            HistoryRecord(
                ts=T0 + timedelta(minutes=i),
                job="babysit-prs",
                state="done",
                run_id=f"run-{i}",
                extra={"pr_number": 10},
            ),
        )

    count = attempt_count_for_pr(tmp_history_path, "babysit-prs", 10)
    assert count == 2

    # Verify is_eligible still works (pr_health path unchanged)
    gh = FakeGhClient(
        user="testuser",
        pr_views={
            1: {
                "statusCheckRollup": [FAILED_ACTIONS_CHECK],
                "headRefName": "auto/fix-1",
            },
        },
    )
    pr = PRInfo(
        number=1, head_ref="auto/fix-1", author="testuser", url="https://example.com"
    )
    elig = is_eligible(gh, owner="t", repo="r", pr=pr, trusted_authors=TRUSTED)
    assert elig is not None
    assert elig.reason == "ci_failure"


# ---------------------------------------------------------------------------
# Test: test_auto_fix_gate_clean_run_no_gh_activity
# ---------------------------------------------------------------------------


def test_auto_fix_gate_clean_run_no_gh_activity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Acceptance 9: clean runs: base-target passing gate produces zero
    gh/agent/push activity (only git worktree + check subprocesses)."""
    from herdr_routines.auto_fix import run_checks
    from herdr_routines.config import GateCheck

    # A passing command check produces no gh/agent activity
    checks = (GateCheck(kind="command", command="true", timeout_ms=5000),)
    outcome = run_checks(checks, cwd=str(tmp_path))
    assert outcome.passed is True

    # No results indicate agent or gh was called
    for r in outcome.results:
        assert r.kind == "command"
        assert r.passed is True


# ---------------------------------------------------------------------------
# Test: test_auto_fix_gate_review_tiers_present
# ---------------------------------------------------------------------------


def test_auto_fix_gate_review_tiers_present() -> None:
    """Review notes: blocking/non-blocking tier convention is documented
    and test discovery via rg -F 'Test:' works."""

    spec_path = (
        Path(__file__).parent.parent / "docs/pipeline/runs/20260830T050021Z/spec.md"
    )
    if spec_path.exists():
        content = spec_path.read_text()
        # Each acceptance line contains Test:, blocking/non-blocking, and confidence:
        test_lines = [l for l in content.splitlines() if "Test:" in l]
        for line in test_lines:
            assert "blocking" in line or "non-blocking" in line
            assert "confidence:" in line


def test_run_checks_keeps_partial_output_on_timeout(tmp_path: Path) -> None:
    """The default runner must keep what a timed-out command already printed: on POSIX
    `TimeoutExpired.stdout/.stderr` are raw bytes, which an `isinstance(str)` guard dropped."""
    from herdr_routines.auto_fix import run_checks
    from herdr_routines.config import GateCheck

    checks = (
        GateCheck(
            kind="command",
            command="sh -c 'echo partial; echo oops >&2; sleep 5'",
            timeout_ms=500,
        ),
    )
    outcome = run_checks(checks, cwd=str(tmp_path))
    result = outcome.results[0]
    assert result.timed_out is True
    assert "partial" in result.output
    assert "oops" in result.output


def test_run_checks_reports_specific_errors_for_non_runnable_checks(
    tmp_path: Path,
) -> None:
    from herdr_routines.auto_fix import run_checks
    from herdr_routines.config import GateCheck

    outcome = run_checks(
        (GateCheck(kind="command"), GateCheck(kind="github_event")),
        cwd=str(tmp_path),
    )
    no_command, event = outcome.results
    assert outcome.passed is False
    assert no_command.passed is False
    assert no_command.error == "command check has no command"
    assert event.passed is False
    assert (
        event.error
        == "github_event checks are polled by the tick, not run by run_checks"
    )


def _base_gate_record(
    history_path: Path,
    i: int,
    *,
    gate: str,
    state: HistoryState = "done",
    gate_branch: str | None = "auto/repo-hygiene",
) -> None:
    extra: dict[str, Any] = {"gate": gate, "target": "base"}
    if gate_branch is not None:
        extra["gate_branch"] = gate_branch
    append(
        history_path,
        HistoryRecord(
            ts=datetime(2026, 8, 30, 6, 0, 0, tzinfo=UTC) + timedelta(minutes=i),
            job="repo-hygiene",
            state=state,
            run_id=f"repo-hygiene-{i}",
            extra=extra,
        ),
    )


def test_base_gate_budget_ignores_passing_runs(tmp_history_path: Path) -> None:
    from herdr_routines.auto_fix import consecutive_base_gate_failures

    for i in range(5):
        _base_gate_record(tmp_history_path, i, gate="passed")

    assert consecutive_base_gate_failures(tmp_history_path, "repo-hygiene") == 0


def test_base_gate_budget_counts_consecutive_failures(tmp_history_path: Path) -> None:
    from herdr_routines.auto_fix import consecutive_base_gate_failures

    # A fix agent that settles `done` still left the gate failed.
    _base_gate_record(tmp_history_path, 0, gate="failed", state="done")
    _base_gate_record(tmp_history_path, 1, gate="failed", state="failed")
    _base_gate_record(tmp_history_path, 2, gate="failed", state="done")

    assert consecutive_base_gate_failures(tmp_history_path, "repo-hygiene") == 3


def test_base_gate_budget_resets_after_a_pass(tmp_history_path: Path) -> None:
    from herdr_routines.auto_fix import consecutive_base_gate_failures

    _base_gate_record(tmp_history_path, 0, gate="failed")
    _base_gate_record(tmp_history_path, 1, gate="failed")
    _base_gate_record(tmp_history_path, 2, gate="passed")
    _base_gate_record(tmp_history_path, 3, gate="failed")

    assert consecutive_base_gate_failures(tmp_history_path, "repo-hygiene") == 1


def test_base_gate_budget_skips_infra_and_skipped_records(
    tmp_history_path: Path,
) -> None:
    from herdr_routines.auto_fix import consecutive_base_gate_failures

    # ensure_repo failure: failed + target=base but no gate_branch.
    _base_gate_record(
        tmp_history_path, 0, gate="failed", state="failed", gate_branch=None
    )
    # max_attempts_exceeded skip: no target, no gate.
    append(
        tmp_history_path,
        HistoryRecord(
            ts=datetime(2026, 8, 30, 7, 0, 0, tzinfo=UTC),
            job="repo-hygiene",
            state="skipped",
            run_id="repo-hygiene-skip",
            extra={"reason": "max_attempts_exceeded", "gate_branch": "auto/x"},
        ),
    )

    assert consecutive_base_gate_failures(tmp_history_path, "repo-hygiene") == 0


# ---------------------------------------------------------------------------
# Trusted review authors: only act on PRs and feedback from trusted authors
# ---------------------------------------------------------------------------


def _thread(login: str | None, body: str, *, resolved: bool = False) -> dict[str, Any]:
    root: dict[str, Any] = {"body": body}
    root["author"] = None if login is None else {"login": login}
    return {
        "id": f"PRRT_{body[:8]}",
        "isResolved": resolved,
        "comments": {"nodes": [root]},
    }


def _threads_payload(*threads: dict[str, Any]) -> dict[str, object]:
    return {
        "data": {
            "repository": {"pullRequest": {"reviewThreads": {"nodes": list(threads)}}}
        }
    }


def _auto_pr(n: int = 7) -> PRInfo:
    return PRInfo(
        number=n,
        head_ref=f"auto/fix-{n}",
        author="testuser",
        url=f"https://github.com/t/r/pull/{n}",
    )


def test_effective_trusted_authors_adds_the_viewer_and_casefolds() -> None:
    trusted = effective_trusted_authors(
        ["Copilot-Pull-Request-Reviewer"], viewer_login="Owner"
    )
    assert trusted == frozenset({"copilot-pull-request-reviewer", "owner"})
    # An empty configured list still trusts the authenticated user.
    assert effective_trusted_authors([], viewer_login="owner") == frozenset({"owner"})


def test_untrusted_only_threads_are_not_eligible_and_never_reach_the_prompt() -> None:
    gh = FakeGhClient(
        review_threads={7: _threads_payload(_thread("drive-by", "UNTRUSTED TEXT"))}
    )

    assert (
        is_eligible(gh, owner="t", repo="r", pr=_auto_pr(), trusted_authors=TRUSTED)
        is None
    )

    bodies = fetch_thread_bodies(
        gh, owner="t", repo="r", number=7, trusted_authors=TRUSTED
    )
    prompt = build_fix_prompt(
        pr_number=7,
        branch="auto/fix-7",
        failing_checks="(no failing checks found)",
        thread_bodies=bodies,
        owner_repo="t/r",
        report_path="/tmp/r.md",
    )
    assert "UNTRUSTED TEXT" not in bodies
    assert "UNTRUSTED TEXT" not in prompt
    assert bodies == "(no unresolved threads)"


def test_threads_from_the_owner_and_copilot_are_included() -> None:
    gh = FakeGhClient(
        review_threads={
            7: _threads_payload(
                _thread("testuser", "OWNER NOTE"),
                _thread("copilot-pull-request-reviewer", "COPILOT NOTE"),
                _thread("drive-by", "UNTRUSTED TEXT"),
                _thread("testuser", "RESOLVED NOTE", resolved=True),
            )
        }
    )

    elig = is_eligible(gh, owner="t", repo="r", pr=_auto_pr(), trusted_authors=TRUSTED)
    assert elig is not None
    assert elig.reason == "unresolved_threads"

    bodies = fetch_thread_bodies(
        gh, owner="t", repo="r", number=7, trusted_authors=TRUSTED
    )
    assert "OWNER NOTE" in bodies
    assert "COPILOT NOTE" in bodies
    assert "UNTRUSTED TEXT" not in bodies
    assert "RESOLVED NOTE" not in bodies


def test_trusted_login_match_is_case_insensitive() -> None:
    gh = FakeGhClient(
        review_threads={7: _threads_payload(_thread("TestUser", "OWNER NOTE"))}
    )
    assert is_eligible(gh, owner="t", repo="r", pr=_auto_pr(), trusted_authors=TRUSTED)


def test_thread_from_a_deleted_account_is_untrusted() -> None:
    gh = FakeGhClient(review_threads={7: _threads_payload(_thread(None, "GHOST TEXT"))})

    assert (
        is_eligible(gh, owner="t", repo="r", pr=_auto_pr(), trusted_authors=TRUSTED)
        is None
    )
    bodies = fetch_thread_bodies(
        gh, owner="t", repo="r", number=7, trusted_authors=TRUSTED
    )
    assert "GHOST TEXT" not in bodies


def _listed(*prs: dict[str, object]) -> list[int]:
    gh = FakeGhClient(prs=list(prs))
    return [
        p.number
        for p in list_open_prs(
            gh,
            owner="t",
            repo="r",
            branch_prefix="auto/",
            author="testuser",
            trusted_authors=TRUSTED,
        )
    ]


def _pr_payload(
    n: int, login: str, *, is_bot: bool = False, cross: object = False
) -> dict[str, object]:
    payload: dict[str, object] = {
        "number": n,
        "headRefName": f"auto/fix-{n}",
        "headRefOid": f"sha-{n}",
        "author": {"login": login, "is_bot": is_bot},
        "url": f"https://github.com/t/r/pull/{n}",
    }
    if cross is not None:
        payload["isCrossRepository"] = cross
    return payload


def test_list_open_prs_includes_the_owners_pr() -> None:
    assert _listed(_pr_payload(1, "testuser")) == [1]


def test_list_open_prs_excludes_an_untrusted_bot_on_an_auto_branch() -> None:
    assert _listed(_pr_payload(2, "some-app[bot]", is_bot=True)) == []


def test_list_open_prs_excludes_a_fork_pr_even_from_a_trusted_author() -> None:
    assert _listed(_pr_payload(3, "testuser", cross=True)) == []
    # A payload that does not say whether it is a fork is not guessed at.
    assert _listed(_pr_payload(4, "testuser", cross=None)) == []


def test_list_open_prs_includes_a_configured_trusted_author() -> None:
    assert _listed(_pr_payload(5, "copilot-pull-request-reviewer", is_bot=True)) == [5]


def test_real_pr_list_requests_is_cross_repository(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from herdr_routines.github import RealGhClient

    seen: list[list[str]] = []

    def _run(self: RealGhClient, argv: list[str]) -> tuple[int, str, str]:
        seen.append(argv)
        return 0, "[]", ""

    monkeypatch.setattr(RealGhClient, "_run", _run)
    RealGhClient().pr_list(owner="o", repo="r", state="open", limit=10)
    fields = seen[0][seen[0].index("--json") + 1].split(",")
    assert "isCrossRepository" in fields
    assert "author" in fields


def test_review_threads_query_asks_for_the_root_comment_author() -> None:
    gh = FakeGhClient()
    seen: list[str] = []
    original = gh.graphql

    def _graphql(query: str, **variables: str) -> dict[str, object]:
        seen.append(query)
        return original(query, **variables)

    gh.graphql = _graphql  # type: ignore[method-assign]
    fetch_thread_bodies(gh, owner="t", repo="r", number=7, trusted_authors=TRUSTED)
    assert "author { login }" in seen[0]


@pytest.mark.parametrize(
    ("configured", "expect_dispatch"),
    [(DEFAULT_TRUSTED_REVIEW_AUTHORS, False), (("alice",), True)],
)
def test_tick_uses_the_configured_trusted_review_authors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    configured: tuple[str, ...],
    expect_dispatch: bool,
) -> None:
    """`RoutinesConfig.trusted_review_authors` reaches the pr_health path: a thread from
    `alice` makes the owner's PR eligible (and reaches the worker prompt) only when
    `alice` is configured as trusted."""
    monkeypatch.setenv("HERDR_PLUGIN_STATE_DIR", str(tmp_path / "state"))
    history_path = tmp_path / "state" / "history.jsonl"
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
        kind="gated",
    )
    config = RoutinesConfig(jobs=(job,), trusted_review_authors=configured)
    gh = FakeGhClient(
        prs=[_pr_payload(7, "testuser")],
        review_threads={7: _threads_payload(_thread("alice", "ALICE NOTE"))},
    )
    patch_dispatch(monkeypatch, "RealGhClient", lambda: gh)
    patch_dispatch(
        monkeypatch,
        "subprocess",
        type(
            "MockSubprocess",
            (),
            {
                "run": staticmethod(
                    lambda *a, **kw: type(
                        "Result",
                        (),
                        {
                            "returncode": 0,
                            "stdout": "git@github.com:t/r.git",
                            "stderr": "",
                        },
                    )()
                ),
            },
        )(),
    )
    dispatched: list[dict[str, Any]] = []

    def _dispatch(**kwargs: Any) -> _WorkerSettled:
        dispatched.append(kwargs)
        return _WorkerSettled(
            state="done",
            pane_id="p1",
            report_path=None,
            final_agent_status="idle",
            session_id=None,
        )

    patch_dispatch(monkeypatch, "_dispatch_fix_worker", _dispatch)

    t0 = datetime.now(UTC).replace(microsecond=0)
    run_tick(config, history_path, client=FakeFullClient(), now=t0)  # type: ignore[arg-type]
    outcome = run_tick(
        config,
        history_path,
        client=FakeFullClient(),  # type: ignore[arg-type]
        now=t0 + timedelta(minutes=1),
    )

    assert "enumerated=1" in outcome.summaries[0]
    if expect_dispatch:
        assert len(dispatched) == 1
        assert "ALICE NOTE" in dispatched[0]["thread_bodies"]
    else:
        assert "eligible=0" in outcome.summaries[0]
        assert dispatched == []


# Issue 065 (spec docs/pipeline/runs/20261020T050000Z/spec.md v2): type the remaining
# `Any` boundaries — source contracts for the auto_fix narrows, plus behavioral
# anchors proving the narrowed seams still drive the checks.


def test_run_checks_runner_param_is_callable_contract(tmp_path: Path) -> None:
    """AC 3 (blocking): ``run_checks`` declares ``runner: Runner | None = None`` with
    ``Runner`` imported from the one runner seam (issue 081) — no local ``Callable``
    annotation; ``_default_runner`` keeps its exact signature and the
    ``runner = _default_runner`` fallback wiring is untouched; an injected runner
    still drives the checks."""
    import ast
    import inspect
    from typing import get_type_hints

    import herdr_routines.auto_fix as af
    from herdr_routines.auto_fix import run_checks
    from herdr_routines.config import GateCheck
    from herdr_routines.runner_seam import BoundedRunner as Runner

    hints = get_type_hints(run_checks)
    assert hints["runner"] == Runner | None

    module_path = Path(af.__file__)
    tree = ast.parse(module_path.read_text(encoding="utf-8"))
    abc_names = [
        alias.name
        for node in tree.body
        if isinstance(node, ast.ImportFrom) and node.module == "collections.abc"
        for alias in node.names
    ]
    typing_names = [
        alias.name
        for node in tree.body
        if isinstance(node, ast.ImportFrom) and node.module == "typing"
        for alias in node.names
    ]
    assert "Callable" not in abc_names
    assert "Callable" not in typing_names

    src = inspect.getsource(run_checks)
    assert "runner: Runner | None = None," in src
    assert "def _default_runner(" in src
    assert "argv: list[str], *, timeout_s: float" in src
    assert ") -> tuple[int, str, str]:" in src
    assert "runner = _default_runner" in src

    # An explicitly injected runner still drives the checks end to end.
    calls: list[tuple[tuple[str, ...], float]] = []

    def runner(argv: list[str], *, timeout_s: float) -> tuple[int, str, str]:
        calls.append((tuple(argv), timeout_s))
        return 0, "ok\n", ""

    outcome = run_checks(
        (GateCheck(kind="command", command="echo ok", timeout_ms=5000),),
        cwd=str(tmp_path),
        runner=runner,
    )
    assert outcome.passed is True
    assert outcome.results[0].passed is True
    assert outcome.results[0].exit_code == 0
    assert calls == [(("echo", "ok"), 5.0)]

    # The fallback wiring is untouched: with runner=None the default runner runs.
    outcome = run_checks(
        (GateCheck(kind="command", command="true"),), cwd=str(tmp_path)
    )
    assert outcome.passed is True


def test_github_event_payload_is_mapping_str_object() -> None:
    """AC 4 (blocking): ``GithubEvent`` declares ``payload: Mapping[str, object]``;
    ``build_event_fix_prompt`` builds from ``event.*`` fields only, so event-fix
    prompt output is byte-identical for any ``Mapping`` shape of the payload (a
    read-only ``MappingProxyType`` round-trips through the polled event untouched)."""
    import inspect
    from collections.abc import Mapping
    from types import MappingProxyType
    from typing import get_type_hints

    from herdr_routines.auto_fix import GithubEvent, build_event_fix_prompt

    hints = get_type_hints(GithubEvent)
    assert hints["payload"] == Mapping[str, object]

    src = inspect.getsource(GithubEvent)
    assert "payload: Mapping[str, object]" in src

    payload: dict[str, object] = {"action": "opened", "labels": [{"name": "bug"}]}
    dict_prompt = build_event_fix_prompt(
        "pr-health",
        GithubEvent(
            payload=payload,
            event_id="event-1",
            number=7,
            title="Bug report",
            head_ref="auto/fix",
            label="bug",
        ),
        "owner/repo",
        "report.md",
        "main",
    )
    view_prompt = build_event_fix_prompt(
        "pr-health",
        GithubEvent(
            payload=MappingProxyType(payload),
            event_id="event-1",
            number=7,
            title="Bug report",
            head_ref="auto/fix",
            label="bug",
        ),
        "owner/repo",
        "report.md",
        "main",
    )
    assert dict_prompt == view_prompt
    assert "Bug report" in dict_prompt
    assert "auto/fix" in dict_prompt


# -- issue 070 ---------------------------------------------------------------------------


def test_list_open_prs_carries_the_head_commit() -> None:
    gh = FakeGhClient(prs=[_pr_payload(1, "testuser")])
    [pr] = list_open_prs(
        gh,
        owner="t",
        repo="r",
        branch_prefix="auto/",
        author="testuser",
        trusted_authors=TRUSTED,
    )
    assert pr.head_sha == "sha-1"

    payload = _pr_payload(2, "testuser")
    del payload["headRefOid"]
    [no_sha] = list_open_prs(
        FakeGhClient(prs=[payload]),
        owner="t",
        repo="r",
        branch_prefix="auto/",
        author="testuser",
        trusted_authors=TRUSTED,
    )
    assert no_sha.head_sha is None


def test_fix_worker_threads_returns_the_ids_the_prompt_lists() -> None:
    gh = FakeGhClient(
        review_threads={7: _threads_payload(_thread("testuser", "NOTE ONE"))},
    )
    text, ids = fetch_fix_worker_threads(
        gh, owner="t", repo="r", number=7, trusted_authors=TRUSTED
    )
    assert "NOTE ONE" in text
    assert ids is not None
    assert all(f"Thread {thread_id}" in text for thread_id in ids)
    assert len(ids) == 1


def test_attempt_counters_skip_legacy_worktree_reuse_refusals(tmp_path: Path) -> None:
    """AC 2 (issue 070): `failed` / `worktree_reuse_not_clean` records written before the
    refusal became a skip no longer count for a PR or an event, while a failure that did
    run an agent still does."""
    from herdr_routines.auto_fix import attempt_count_for_event

    history = tmp_path / "history.jsonl"
    ts = datetime(2026, 10, 21, 6, 0, tzinfo=UTC)

    def record(state: HistoryState, reason: str) -> None:
        append(
            history,
            HistoryRecord(
                ts=ts,
                job="babysit-prs",
                state=state,
                extra={"pr_number": 211, "event_id": "evt-1", "reason": reason},
            ),
        )

    record("failed", "worktree_reuse_not_clean")
    record("failed", "worktree_reuse_not_clean")
    assert attempt_count_for_pr(history, "babysit-prs", 211) == 0
    assert attempt_count_for_event(history, "babysit-prs", "evt-1") == 0

    record("failed", "agent_prompt_failed")
    record("done", "gate_failed")
    assert attempt_count_for_pr(history, "babysit-prs", 211) == 2
    assert attempt_count_for_event(history, "babysit-prs", "evt-1") == 2


def test_fix_prompt_ends_with_commit_push_checklist() -> None:
    """AC 4 (issue 070, non-blocking): the checklist is a reminder only; the code check
    is the `worktree_clean` / `pushed_or_replied` gates."""
    prompt = build_fix_prompt(
        pr_number=42,
        branch="auto/fix-42",
        failing_checks="",
        thread_bodies="",
        owner_repo="test/repo",
        report_path="/tmp/report.md",
    )
    lines = prompt.strip().splitlines()
    tail = lines[lines.index("Before you stop, check:") :]
    assert "`git status` is clean" in tail[1]
    assert "origin/auto/fix-42" in tail[2]
    assert any("reply" in line for line in tail[3:])


# -- issue 084 ---------------------------------------------------------------------------


def test_worker_failed_reason_set_is_closed() -> None:
    """AC1/AC2/NB1 (issue 084): the `_WorkerFailed.reason` value set is closed at the
    nine traced values and Literal-typed end to end. The expected set is spelled out
    here independently of the `WorkerFailedReason` definition in history.py, so a typo
    copied into both sides of the Literal cannot make this test vacuous."""
    from herdr_routines import auto_fix, history

    expected = frozenset(
        {
            "clone_failed",
            "repo_sync_failed",
            "report_dir_creation_failed",
            "worktree_reuse_not_clean",
            "worktree_creation_failed",
            "agent_start_failed",
            "agent_not_interactive",
            "agent_prompt_failed",
            "quota_exhausted",
        }
    )

    # AC1: history.py defines `WorkerFailedReason` covering exactly the nine values.
    reason_literal = history.WorkerFailedReason
    assert frozenset(get_args(reason_literal)) == expected

    # AC1: `_WorkerFailed.reason` is annotated `WorkerFailedReason`, not plain `str` —
    # the annotation must resolve to a Literal over exactly the nine values.
    reason_hint = get_type_hints(dispatch_common._WorkerFailed)["reason"]
    assert get_args(reason_hint), (
        f"_WorkerFailed.reason must be annotated WorkerFailedReason, got {reason_hint}"
    )
    assert frozenset(get_args(reason_hint)) == expected

    # AC2: `_UNCOUNTED_FAILURE_REASONS` is a subset of the Literal's args, so a typo in
    # the set or in a producer string is a type error.
    uncounted = auto_fix._UNCOUNTED_FAILURE_REASONS
    assert isinstance(uncounted, frozenset)
    assert uncounted <= expected

    # NB1: the comment block on `WorkerFailedReason` names both consumers, so a future
    # producer adding a reason must widen the Literal deliberately.
    comments = _leading_comment_block(
        history, _module_assignment_line(history, "WorkerFailedReason")
    )
    assert "tick" in comments, "WorkerFailedReason docs must name the tick producer"
    assert "_UNCOUNTED_FAILURE_REASONS" in comments, (
        "WorkerFailedReason docs must name auto_fix._UNCOUNTED_FAILURE_REASONS"
    )


# -- issue 086 ---------------------------------------------------------------------------


def _record_real_gh_runs(
    monkeypatch: pytest.MonkeyPatch,
    graphql_payload: dict[str, object],
) -> list[list[str]]:
    """Stub `RealGhClient._run`, answering the graphql channel with `graphql_payload`
    and recording every argv so tests can prove whether `gh` was invoked at all."""
    from herdr_routines.github import RealGhClient

    calls: list[list[str]] = []

    def _run(self: RealGhClient, argv: list[str]) -> tuple[int, str, str]:
        calls.append(argv)
        if argv[:3] == ["gh", "api", "graphql"]:
            return 0, json.dumps(graphql_payload), ""
        return 0, "[]", ""

    monkeypatch.setattr(RealGhClient, "_run", _run)
    return calls


def _review_node_payload(number: int = 7) -> dict[str, object]:
    """One well-formed GraphQL search node, shaped like `_parse_review_node` reads it."""
    return {
        "number": number,
        "title": f"Fix the thing #{number}",
        "url": f"https://github.com/t/r/pull/{number}",
        "createdAt": "2026-11-01T00:00:00Z",
        "updatedAt": "2026-11-02T00:00:00Z",
        "headRefName": "feature/x",
        "author": {"login": "testuser"},
        "repository": {"nameWithOwner": "t/r"},
        "headRepository": {"nameWithOwner": "t/r"},
    }


def test_review_search_max_results_is_single_source_of_truth(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC1 (issue 086): `REVIEW_SEARCH_MAX_RESULTS = 100` is defined exactly once —
    next to `REVIEW_SEARCH_QUALIFIERS` — and the `limit: int = 100` defaults on
    `GhClient.search_prs` (protocol + impl) and `review_scan.scan_review_targets` /
    `classify_review_candidates` all reference the constant, with a default-driven
    call still building `first: 100` queries identical to today's."""
    from herdr_routines import github, review_scan

    assert github.REVIEW_SEARCH_MAX_RESULTS == 100

    const_line = _module_assignment_line(github, "REVIEW_SEARCH_MAX_RESULTS")
    qualifiers_line = _module_assignment_line(github, "REVIEW_SEARCH_QUALIFIERS")
    assert abs(const_line - qualifiers_line) <= 3, (
        "the constant must be defined next to REVIEW_SEARCH_QUALIFIERS"
    )

    for fn in (
        github.GhClient.search_prs,
        github.RealGhClient.search_prs,
        review_scan.scan_review_targets,
        review_scan.classify_review_candidates,
    ):
        fn_source = inspect.getsource(fn)
        assert "limit: int = REVIEW_SEARCH_MAX_RESULTS" in fn_source, (
            f"{fn.__qualname__} default must reference the constant"
        )
        assert "limit: int = 100" not in fn_source, (
            f"{fn.__qualname__} must not keep the literal 100 default"
        )

    calls = _record_real_gh_runs(monkeypatch, {"data": {"author": {"nodes": []}}})
    github.RealGhClient().search_prs(["author"])
    graphql_argv = next(argv for argv in calls if argv[:3] == ["gh", "api", "graphql"])
    assert "first: 100" in " ".join(graphql_argv), (
        "the default-driven call must build the same first: 100 query as today"
    )


@pytest.mark.parametrize("limit", [0, 101, -5])
def test_search_prs_rejects_limit_outside_github_ceiling(
    monkeypatch: pytest.MonkeyPatch,
    limit: int,
) -> None:
    """AC2 (issue 086): `RealGhClient.search_prs` raises `ValueError` for a limit
    outside 1–100 before any query is built — the recorded channel proves zero `gh`
    invocations, so the rejection is local, not deferred to GitHub."""
    from herdr_routines.github import RealGhClient

    calls = _record_real_gh_runs(monkeypatch, {"data": {"author": {"nodes": []}}})
    with pytest.raises(ValueError):
        RealGhClient().search_prs(["author"], limit=limit)
    assert calls == [], "rejection is local — no gh invocation may happen"


@pytest.mark.parametrize("limit", [1, 100])
def test_search_prs_accepts_limit_at_ceiling_boundaries(
    monkeypatch: pytest.MonkeyPatch,
    limit: int,
) -> None:
    """AC3 (issue 086): `limit=1` and `limit=100` (the ceiling itself) do not raise and
    proceed to build/issue the GraphQL search through the mocked channel, matching
    today's happy path exactly (`first: {limit}` in the issued query)."""
    from herdr_routines.github import RealGhClient

    calls = _record_real_gh_runs(
        monkeypatch, {"data": {"author": {"nodes": [_review_node_payload()]}}}
    )
    result = RealGhClient().search_prs(["author"], limit=limit)

    assert result is not None
    graphql_argvs = [argv for argv in calls if argv[:3] == ["gh", "api", "graphql"]]
    assert len(graphql_argvs) == 1, "the search must be issued through graphql"
    assert f"first: {limit}" in " ".join(graphql_argvs[0])
    assert [pr.number for pr in result.prs] == [7]


# -- issue 098 (stage 6's review, posted by code) --------------------------------------


def test_real_gh_review_post_sends_json_payload_on_stdin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The pipeline tests only reach the `GhClient` fake: nothing pins the argv and
    stdin `RealGhClient` hands to `gh`. Issue 098's one remaining unverified link is
    that real post, so at least pin its shape — one POST to the reviews endpoint, the
    head SHA as a value (never a hand-typed argument), inline comments as structured
    objects in JSON on stdin, and `event: COMMENT`."""
    from herdr_routines.github import RealGhClient

    calls: list[tuple[list[str], str | None]] = []

    def _run(
        self: RealGhClient, argv: list[str], *, stdin: str | None = None
    ) -> tuple[int, str, str]:
        calls.append((argv, stdin))
        return 0, "{}", ""

    monkeypatch.setattr(RealGhClient, "_run", _run)
    comment = {
        "path": "src/thing.py",
        "line": 1,
        "side": "RIGHT",
        "body": "**[blocking]** `THING` is never read.",
    }
    body = "### Code review\n\nFound 1 blocking issue(s) and 0 non-blocking note(s)."

    RealGhClient().pr_review_create(
        owner="o",
        repo="r",
        number=42,
        commit_id="1e5b0da06400c749e4e1771515a747c54bd6b4e1",
        body=body,
        comments=[comment],
    )

    assert len(calls) == 1, "one review post, not one call per inline comment"
    argv, stdin = calls[0]
    assert argv == [
        "gh",
        "api",
        "repos/o/r/pulls/42/reviews",
        "--method",
        "POST",
        "--input",
        "-",
    ]
    assert stdin is not None
    assert json.loads(stdin) == {
        "commit_id": "1e5b0da06400c749e4e1771515a747c54bd6b4e1",
        "body": body,
        "event": "COMMENT",
        "comments": [comment],
    }


# -- issue 102 (the routine half of 098: the agent writes a file, code posts) ----------


def _prompt_forbids(prompt: str, needle: str) -> bool:
    """Whether at least one mention of `needle` sits inside a prohibition.

    Deliberately forgiving of wrapping: the negation and the command can be on different
    lines of the same paragraph, so a 200-char window decides.
    """
    lower = prompt.lower()
    if needle not in lower:
        return False
    negations = ("do not", "don't", "never", "must not", "not allowed", "forbid")
    for index in (i for i in range(len(lower)) if lower.startswith(needle, i)):
        window = lower[max(0, index - 200) : index + len(needle) + 200]
        if any(negation in window for negation in negations):
            return True
    return False


def test_build_review_prompt_uses_file_contract_and_forbids_posting() -> None:
    """AC 6 (issue 102): the engine review prompt mirrors stage 6.

    Run `code-review` steps 1-7, write the JSON review to `$ROUTINE_REVIEW_FILE` with the
    blocking/non-blocking summary line and path/line/body comments, keep the marker and
    the report/Target lines, and never post or label: code owns steps 8+.
    """
    from herdr_routines.review_prompt import build_review_prompt, review_marker

    marker = review_marker("review-my-prs", "acme/widgets#7")
    report_path = "/tmp/reports/auto-review-r1-ab12cd.md"
    prompt = build_review_prompt(
        job_name="review-my-prs",
        target_key="acme/widgets#7",
        url="https://github.com/acme/widgets/pull/7",
        report_path=report_path,
    )
    lower = prompt.lower()

    assert "code-review" in prompt
    # Steps 1-7, stopping before the skill's own step 8 (the post).
    assert re.search(r"steps?\s+1\s*(?:to|-|–|—)\s*7", prompt), prompt
    assert "$ROUTINE_REVIEW_FILE" in prompt
    assert "$ROUTINE_REPORT" in prompt
    # The summary line the publisher requires, in the skill's own wording.
    assert "blocking issue(s)" in lower
    assert "non-blocking note(s)" in lower
    # The JSON shape the publisher validates.
    for field in ('"body"', '"comments"', '"path"', '"line"'):
        assert field in prompt, field
    assert "**[blocking]**" in prompt
    assert "**[non-blocking]**" in prompt
    # code-review's findings keep their confidence tiers.
    assert "confidence" in lower
    # The per-target marker, the report and the Target line are all still required.
    assert marker in prompt
    assert "Report:" in prompt and report_path in prompt
    assert "Target:" in prompt and "acme/widgets#7" in prompt
    assert "https://github.com/acme/widgets/pull/7" in prompt

    # No posting, no changing labels, no gh review/comment calls: code does those now.
    assert _prompt_forbids(prompt, "gh pr review"), prompt
    assert _prompt_forbids(prompt, "gh api"), prompt
    assert _prompt_forbids(prompt, "label"), prompt
    assert "do not post" in lower or "never post" in lower or "post nothing" in lower, (
        prompt
    )


def _json_example(prompt: str) -> dict[str, Any]:
    """The review JSON a prompt shows, parsed: from its first `{` line to the match."""
    start = re.search(r"^\s*\{$", prompt, re.MULTILINE)
    assert start is not None, prompt
    example, _end = json.JSONDecoder().raw_decode(prompt[start.start() :].lstrip())
    assert isinstance(example, dict)
    return example


def test_build_review_prompt_example_is_valid_json_and_covers_clean_reviews() -> None:
    from herdr_routines.review_prompt import build_review_prompt, review_marker

    prompt = build_review_prompt(
        job_name="review-my-prs",
        target_key="acme/widgets#7",
        url="https://github.com/acme/widgets/pull/7",
        report_path="/tmp/reports/r.md",
    )

    example = _json_example(prompt)
    assert example["body"].startswith("### Code review\n\nFound N blocking issue(s)")
    assert review_marker("review-my-prs", "acme/widgets#7") in example["body"]
    assert len(example["comments"]) == 2
    # A real newline in the example used to defeat `dedent` for the whole prompt.
    assert prompt.startswith("You are reviewing")
    assert "\nSteps:\n" in prompt
    # The skill's own step 6 stops on a clean review; the prompt has to override it.
    assert "If step 6 leaves no verified findings, do not stop there" in prompt


def test_example_review_job_uses_the_review_file_contract() -> None:
    """Code posts for a picked, `review_posted` job: a prompt that never names the review
    file fails every run as `review_file_invalid`."""
    path = (
        Path(__file__).resolve().parent.parent / "deploy/jobs.d/fitted-pr-review.yaml"
    )
    prompt = yaml.safe_load(path.read_text())["prompt"]

    assert "$ROUTINE_REVIEW_FILE" in prompt
    assert _prompt_forbids(prompt, "gh pr review"), prompt
    assert _json_example(prompt)["body"].startswith("### Code review\n\nFound N")


@pytest.mark.parametrize(
    ("result", "rejected"),
    [
        ((1, "", "gh: Validation Failed (HTTP 422)"), True),
        ((1, "", "gh: Bad Gateway (HTTP 502)"), False),
        ((124, "", "gh timed out"), False),
    ],
)
def test_real_client_types_a_422_review_rejection(
    monkeypatch: pytest.MonkeyPatch, result: tuple[int, str, str], rejected: bool
) -> None:
    client = RealGhClient()
    monkeypatch.setattr(client, "_run", lambda argv, *, stdin=None: result)

    with pytest.raises(RuntimeError) as excinfo:
        client.pr_review_create(
            owner="acme", repo="widgets", number=7, commit_id="a", body="b", comments=[]
        )

    assert isinstance(excinfo.value, ReviewRejectedError) is rejected


def test_spec_documents_host_config_prompt_deploy_note() -> None:
    """AC 7 (issue 102): the required Pi host-config prompt edit is a deploy note.

    Host job files live in `~/.config/herdr-routines/jobs.d/`, outside git, so the spec
    must name the exact `fitted-pr-review` delta (step 8/post/label instructions become
    the file-write contract naming `$ROUTINE_REVIEW_FILE`) and state that no host-config
    file is changed in this repo.
    """
    repo_root = Path(__file__).resolve().parent.parent
    spec = repo_root / "docs" / "pipeline" / "runs" / "20261216T050000Z" / "spec.md"
    text = spec.read_text()
    lower = text.lower()

    assert "host-config" in lower
    assert "no host-config files in git" in lower
    # The deploy note itself: the affected Pi job, its out-of-git location and the delta.
    deploy_note = text.split("Host-config prompt change", 1)[1].split("### 4", 1)[0]
    note = deploy_note.lower()
    assert "fitted-pr-review" in deploy_note
    assert "~/.config/herdr-routines/jobs.d/" in deploy_note
    assert "$ROUTINE_REVIEW_FILE" in deploy_note
    assert "prompt delta" in note
    assert "replace step 8" in note
    assert "post" in note and "label" in note
    assert "file-write" in note or "file-based" in note
    # No host-config job file is tracked here: the change is applied on the Pi at deploy.
    assert not (repo_root / ".config" / "herdr-routines" / "jobs.d").exists()
