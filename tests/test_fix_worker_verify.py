"""Issue 070: a fix worker's `done` is its word, so the PR-target tick checks it.

Every test here drives `run_tick` against a real git repo whose PR branch is already
checked out in a retained worktree (what the pipeline orchestrator leaves behind), with a
fake gh whose PR head and review threads the fake worker can change while it "runs"."""

import re
import shutil
import subprocess
from collections.abc import Callable
from contextlib import suppress
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any

import pytest

from herdr_routines import tick
from herdr_routines.auto_fix import attempt_count_for_pr
from herdr_routines.config import GateCheck, Job, RoutinesConfig
from herdr_routines.dispatch_common import Occurrence
from herdr_routines.github import GitHubError, PullRequestDetail, ReviewFeedback
from herdr_routines.herdr import HerdrCliError, PromptWatchdogKilled
from herdr_routines.history import (
    HistoryExtra,
    HistoryRecord,
    append,
    read_job,
)
from herdr_routines.repos import CheckoutBusy
from herdr_routines.runner import (
    make_run_id,
)
from herdr_routines.schedule import is_stale, open_run
from herdr_routines.tick import run_tick
from tests.dispatch_modules import patch_dispatch
from tests.fake_github import FakeGitHub, check, pr
from tests.gh_wire import GhWire, read_wire

BRANCH = "auto/pipeline-20261021T050000Z"
SHA_BEFORE = "sha-before"
SHA_AFTER = "sha-after"
PR_NUMBER = 211
WALL_BODY = "model quota exhausted"
_SCREENS = Path(__file__).parent / "fixtures" / "opencode2_screens"
# How one prompted worker ends: (settled status, screen it leaves behind).
_ENDINGS: dict[str, tuple[str, str | None]] = {
    "idle": ("idle", None),
    "blocked": ("blocked", None),
    "quota_during_wait": ("killed", "quota_shaped_retry"),
    "quota_blocked": ("blocked", "quota_zen_free_limit_modal_blocked"),
    "quota_settled": ("idle", "quota_shaped_settled_error"),
}


def _branch_of(number: int) -> str:
    return BRANCH if number == PR_NUMBER else f"auto/pr-{number}"


def _git(*args: str, cwd: Path) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


def _init_repo(tmp_path: Path) -> tuple[Path, Path]:
    """A repo with `main` and the PR branch, an `origin` remote naming acme/widgets, and
    the branch held by a retained worktree. Returns (repo, retained worktree)."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git("init", "-b", "main", cwd=repo)
    _git("config", "user.email", "test@example.com", cwd=repo)
    _git("config", "user.name", "Test", cwd=repo)
    _git("remote", "add", "origin", "git@github.com:acme/widgets.git", cwd=repo)
    (repo / "README.md").write_text("hello\n")
    _git("add", "README.md", cwd=repo)
    _git("commit", "-m", "initial", cwd=repo)
    _git("branch", BRANCH, cwd=repo)
    retained = tmp_path / "orchestrator-worktree"
    _git("worktree", "add", str(retained), BRANCH, cwd=repo)
    return repo, retained


class FakeGh:
    """GitHub's PRs in `numbers` (by default one): failing CI (so each is eligible), a
    movable head, and review threads kept as plain dicts so a worker can reply to them
    mid-run. `client` is the `GhClient` over them."""

    def __init__(
        self,
        *,
        thread_ids: tuple[str, ...] = (),
        numbers: tuple[int, ...] = (PR_NUMBER,),
    ) -> None:
        self.head = SHA_BEFORE
        self.numbers = numbers
        self.pushed: set[int] = set()
        # The head of a PR that moves on its own, instead of `head`.
        self.heads: dict[int, str] = {}
        self.unknown_head: set[int] = set()
        self.threads: dict[str, list[dict[str, Any]]] = {
            tid: [_comment("testuser", "please fix", "2026-10-21T04:00:00Z")]
            for tid in thread_ids
        }
        self.client = FakeGitHub(
            on={
                "open_prs": self._open_prs,
                "pull_request": self._pull_request,
                "review_feedback": lambda *, number: self.feedback(),
            }
        )

    def reply(self, thread_id: str, *, at: datetime, author: str = "testuser") -> None:
        self.threads[thread_id].append(
            _comment(author, "done: won't fix, because ...", at.isoformat())
        )

    def feedback(self, *, resolved: bool | None = None) -> ReviewFeedback:
        """The threads as the real adapter reads them. Replying resolves a thread (the
        fix prompt says to), so the gate must find it by id rather than among the
        unresolved ones; `resolved` overrides that."""
        nodes = [
            {
                "id": tid,
                "isResolved": len(comments) > 1 if resolved is None else resolved,
                "comments": {"totalCount": len(comments), "nodes": comments},
            }
            for tid, comments in self.threads.items()
        ]
        return read_wire(
            GhWire(threads=nodes),
            lambda gh: gh.review_feedback(owner="acme", repo="widgets", number=1),
        )

    def _pr(self, number: int, head_sha: str | None) -> PullRequestDetail:
        return pr(
            number,
            head_ref=_branch_of(number),
            head_sha=head_sha,
            url=f"https://github.com/acme/widgets/pull/{number}",
            checks=(check("ci", "FAILURE"),),
        )

    def _head_of(self, number: int) -> str:
        return SHA_AFTER if number in self.pushed else self.heads.get(number, self.head)

    def _open_prs(self) -> tuple[PullRequestDetail, ...]:
        return tuple(
            self._pr(n, None if n in self.unknown_head else self._head_of(n))
            for n in self.numbers
        )

    def _pull_request(self, *, number: int) -> PullRequestDetail:
        return self._pr(number, self._head_of(number))


def _comment(login: str, body: str, created_at: str) -> dict[str, Any]:
    return {"author": {"login": login}, "body": body, "createdAt": created_at}


class FakeWorkerClient:
    """Enough of HerdrClient to end a fix worker. `on_prompt(cwd)` is what the worker does
    to the world while it runs. Each prompt ends as the next of `endings` (a key of
    `_ENDINGS`), then as `ending`."""

    def __init__(self, on_prompt: Callable[[str], None] | None = None) -> None:
        self.on_prompt = on_prompt
        self.ending = "idle"
        self.endings: list[str] = []
        # PRs whose worker has a quota marker on screen whatever the provider does.
        self.marker_on: set[int] = set()
        self.cwd: str | None = None
        self.prompts = 0
        self.started: list[str] = []
        self.models: list[str | None] = []
        self.notifications: list[tuple[str, str | None, str]] = []
        self._registered: dict[str, str] = {}
        self._panes: dict[str, str] = {}
        self._screen = ""

    def tab_create(self, *, cwd, label=None):
        self.cwd = cwd
        return f"w{len(self.started) + 1}:p1"

    def agent_start(
        self, *, name, kind, pane_id, start_timeout_ms, model=None, session_id=None
    ):
        self.started.append(name)
        self.models.append(model)
        self._panes[pane_id] = name
        self._registered[name] = "working"

    def agent_interactive_ready(self, target):
        return True

    def agent_prompt_wait_with_watchdog(
        self, *, target, text, timeout_ms, poll_interval_s=30.0, on_poll=None
    ):
        self.prompts += 1
        ending = self.endings.pop(0) if self.endings else self.ending
        number = re.search(r"-pr(\d+)", target)
        if number is not None and int(number[1]) in self.marker_on:
            ending = "quota_settled"
        status, screen = _ENDINGS[ending]
        self._screen = (_SCREENS / f"{screen}.txt").read_text() if screen else ""
        if self.on_prompt is not None:
            assert self.cwd is not None
            self.on_prompt(self.cwd)
        if status == "killed":
            raise PromptWatchdogKilled(
                "failure marker matched",
                marker="Free usage exceeded",
                screen_text=self._screen,
            )
        self._registered[target] = status
        return status

    def agent_read_visible(self, target, *, lines=200):
        return self._screen

    def pane_close(self, pane_id):
        self._registered.pop(self._panes.pop(pane_id, ""), None)

    def agent_statuses(self) -> dict[str, str]:
        return dict(self._registered)

    def notification_show(self, title, *, body=None, sound="none"):
        self.notifications.append((title, body, sound))

    def blocked_notifications(self) -> list[tuple[str, str | None, str]]:
        return [n for n in self.notifications if "blocked" in n[0]]


class World:
    """One job, one repo, one fake gh, ticked a minute (or more) at a time."""

    def __init__(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        *,
        gh: FakeGh,
        client: FakeWorkerClient,
        t0: datetime | None = None,
        **job_overrides: Any,
    ) -> None:
        self.repo, self.retained = _init_repo(tmp_path)
        self.tmp_path = tmp_path
        for number in range(200, 210):
            _git("branch", _branch_of(number), cwd=self.repo)
        self.gh = gh
        self.client = client
        monkeypatch.setenv("HERDR_PLUGIN_STATE_DIR", str(tmp_path / "state"))
        self.history_path = tmp_path / "state" / "history.jsonl"
        patch_dispatch(monkeypatch, "RealGhClient", lambda: gh.client)
        patch_dispatch(monkeypatch, "ensure_repo", lambda job: job.repo)
        self.job = replace(_job(self.repo), **job_overrides)
        self.config = RoutinesConfig(jobs=(self.job,))
        self.t0 = t0 or datetime.now(UTC).replace(microsecond=0)
        run_tick(self.config, self.history_path, client=client, now=self.t0)  # type: ignore[arg-type] # registers
        self.minutes = 0
        self.summary = ""

    def tick(self, after_minutes: int = 1) -> datetime:
        self.minutes += after_minutes
        now = self.t0 + timedelta(minutes=self.minutes)
        outcome = run_tick(
            self.config,
            self.history_path,
            client=self.client,  # type: ignore[arg-type]
            now=now,
        )
        self.summary = outcome.summaries[0]
        return now

    def manual_run(self, at: datetime, *, trigger: str = "manual") -> None:
        """What `herdr-routines run` does at `at`, or a `/job` message (`request`)."""
        tick.dispatch_manual_occurrence(
            self.job,
            self.history_path,
            Occurrence(make_run_id(self.job.name, at), HistoryExtra(trigger=trigger)),
            client=self.client,  # type: ignore[arg-type]
            now=at,
        )

    def hold_dirty(self, number: int) -> None:
        """Leave PR `number`'s branch in a worktree with uncommitted changes."""
        held = self.tmp_path / f"dirty-{number}"
        _git("worktree", "add", str(held), _branch_of(number), cwd=self.repo)
        _dirty(str(held))

    def records(self) -> list[HistoryRecord]:
        return read_job(self.history_path, self.job.name)

    def rows(self, reason: str) -> list[HistoryRecord]:
        return [
            r for r in self.records() if r.extra and r.extra.get("reason") == reason
        ]

    def wall_notifications(self) -> list[tuple[str, str | None, str]]:
        return [n for n in self.client.notifications if WALL_BODY in (n[1] or "")]

    def pr_records(self, number: int = PR_NUMBER) -> list[HistoryRecord]:
        """What the tick said about the PR, without the rows of its starting workers."""
        return [
            r
            for r in self.records()
            if r.extra and r.extra.get("pr_number") == number and r.state != "running"
        ]

    def last_pr_record(self, number: int = PR_NUMBER) -> HistoryRecord:
        return self.pr_records(number)[-1]

    def tick_report(self, record: HistoryRecord) -> str:
        return (tmp_reports(self.history_path) / f"{record.run_id}.md").read_text()


def tmp_reports(history_path: Path) -> Path:
    return history_path.parent / "reports"


def _job(repo: Path) -> Job:
    return Job(
        name="babysit-prs",
        enabled=True,
        cron="* * * * *",
        repo=repo,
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


def _dirty(cwd: str) -> None:
    (Path(cwd) / "leftover.txt").write_text("edited, never committed\n")


def _verify_by_gate(record: HistoryRecord) -> dict[str, tuple[bool, str | None]]:
    assert record.extra is not None
    results: Any = record.extra["verify"]
    return {v["gate"]: (v["passed"], v["reason"]) for v in results}


def test_fix_worker_done_with_dirty_worktree_recorded_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC1 (issue 070): the #211 incident. The worker edits files in the retained worktree,
    commits nothing and pushes nothing, yet its agent settles `idle`. That is `failed`
    with the dirty tree as the reason (it outranks "pushed nothing" because it is what
    wedges the branch), and both gates are on the record."""
    world = World(
        tmp_path, monkeypatch, gh=FakeGh(), client=FakeWorkerClient(on_prompt=_dirty)
    )

    world.tick()

    record = world.last_pr_record()
    assert record.state == "failed"
    assert record.extra is not None
    assert record.extra["final_agent_status"] == "idle"
    assert record.extra["reason"] == "worker_left_uncommitted_changes"
    assert _verify_by_gate(record) == {
        "worktree_clean": (False, "worker_left_uncommitted_changes"),
        "pushed_or_replied": (False, "worker_pushed_nothing"),
    }
    assert record.extra["worktree_path"] == str(world.retained)


def test_fix_worker_done_pushing_nothing_recorded_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC1: a clean tree is not proof of work. The PR head did not move and no thread was
    answered, so a CI-only fix that pushed nothing is `failed`."""
    world = World(tmp_path, monkeypatch, gh=FakeGh(), client=FakeWorkerClient())

    world.tick()

    record = world.last_pr_record()
    assert record.state == "failed"
    assert record.extra is not None
    assert record.extra["reason"] == "worker_pushed_nothing"
    assert _verify_by_gate(record)["worktree_clean"] == (True, None)


def test_fix_worker_done_with_new_head_recorded_done(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gh = FakeGh()

    def push(cwd: str) -> None:
        gh.head = SHA_AFTER

    world = World(tmp_path, monkeypatch, gh=gh, client=FakeWorkerClient(on_prompt=push))

    world.tick()

    record = world.last_pr_record()
    assert record.state == "done"
    assert record.extra is not None
    assert "reason" not in record.extra
    assert _verify_by_gate(record) == {
        "worktree_clean": (True, None),
        "pushed_or_replied": (True, None),
    }


def test_fix_worker_reply_only_on_every_thread_recorded_done(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Answering every thread it was given ("won't fix, because ...") is a legitimate
    outcome without a push: the head is unchanged and the run is still `done`."""
    gh = FakeGh(thread_ids=("t1", "t2"))
    now = datetime.now(UTC)

    def reply_to_all(cwd: str) -> None:
        for tid in ("t1", "t2"):
            gh.reply(tid, at=now + timedelta(minutes=2))

    world = World(
        tmp_path, monkeypatch, gh=gh, client=FakeWorkerClient(on_prompt=reply_to_all)
    )

    world.tick()

    record = world.last_pr_record()
    assert gh.head == SHA_BEFORE
    assert record.state == "done"
    assert _verify_by_gate(record)["pushed_or_replied"] == (True, None)


def test_fix_worker_replied_to_some_threads_recorded_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One answered thread out of two is not "a reply on each thread it was given"."""
    gh = FakeGh(thread_ids=("t1", "t2"))
    now = datetime.now(UTC)

    def reply_to_one(cwd: str) -> None:
        gh.reply("t1", at=now + timedelta(minutes=2))

    world = World(
        tmp_path, monkeypatch, gh=gh, client=FakeWorkerClient(on_prompt=reply_to_one)
    )

    world.tick()

    record = world.last_pr_record()
    assert record.state == "failed"
    assert record.extra is not None
    assert record.extra["reason"] == "worker_pushed_nothing"


def test_fix_worker_stale_reply_does_not_count(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A reply that predates the dispatch cannot satisfy a worker that wrote none."""
    gh = FakeGh(thread_ids=("t1",))
    gh.reply("t1", at=datetime.now(UTC) - timedelta(hours=1))
    # The thread is unresolved at dispatch (the fake resolves on a reply, so reopen it).
    world = World(tmp_path, monkeypatch, gh=gh, client=FakeWorkerClient())
    gh.client.on["review_feedback"] = lambda *, number: gh.feedback(resolved=False)

    world.tick()

    record = world.last_pr_record()
    assert record.state == "failed"
    assert record.extra is not None
    assert record.extra["reason"] == "worker_pushed_nothing"


def test_worktree_reuse_not_clean_does_not_consume_attempt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC2: a refusal that never launched an agent spends no attempt. Four ticks against a
    dirty retained worktree (budget is 3) all refuse, none reaches max_attempts_exceeded,
    no agent ever starts, and once the tree is clean the next tick dispatches at attempt 0.
    """
    client = FakeWorkerClient()
    world = World(tmp_path, monkeypatch, gh=FakeGh(), client=client)
    _dirty(str(world.retained))

    for _ in range(4):
        world.tick()

    records = world.pr_records()
    assert [(r.state, r.extra and r.extra["reason"]) for r in records] == [
        ("skipped", "worktree_reuse_not_clean")
    ] * 4
    assert client.prompts == 0
    assert attempt_count_for_pr(world.history_path, world.job.name, PR_NUMBER) == 0

    (world.retained / "leftover.txt").unlink()
    world.tick()

    last = world.last_pr_record()
    assert last.extra is not None
    assert last.extra["attempt"] == 0
    assert client.prompts == 1


def test_dirty_worktree_refusal_notifies_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC2: a wedged worktree always needs a human, so the first refusal notifies at the
    failure tier (the default `terminal` policy delivers it) and names the path; the next
    refusals for the same path stay silent."""
    client = FakeWorkerClient()
    world = World(tmp_path, monkeypatch, gh=FakeGh(), client=client)
    _dirty(str(world.retained))

    world.tick()
    assert len(client.blocked_notifications()) == 1
    _title, body, sound = client.blocked_notifications()[0]
    assert str(world.retained) in (body or "")
    assert sound == "request"

    world.tick()
    world.tick()
    assert len(client.blocked_notifications()) == 1


def test_pr_branch_known_only_from_origin_gets_a_worktree_on_that_branch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The worker pushes from its worktree, so it must be on the PR branch, not detached."""
    seen: list[tuple[Path, str]] = []

    def on_prompt(cwd: str) -> None:
        head = subprocess.run(
            ["git", "symbolic-ref", "--short", "HEAD"],
            cwd=cwd,
            check=False,
            capture_output=True,
            text=True,
        )
        seen.append((Path(cwd), head.stdout.strip()))

    client = FakeWorkerClient(on_prompt=on_prompt)
    world = World(tmp_path, monkeypatch, gh=FakeGh(numbers=(201,)), client=client)
    branch = _branch_of(201)
    _git("update-ref", f"refs/remotes/origin/{branch}", branch, cwd=world.repo)
    _git("branch", "-D", branch, cwd=world.repo)

    world.tick()

    assert seen == [(world.repo / ".worktrees" / "autofix-pr201", branch)]


def test_dirty_worktree_after_settle_already_notified_stays_silent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The settle that left the tree dirty already notified (its body names the path), so
    the refusal on the next tick is not a second alert for the same worktree."""
    client = FakeWorkerClient(on_prompt=_dirty)
    world = World(tmp_path, monkeypatch, gh=FakeGh(), client=client)

    world.tick()
    (note,) = client.blocked_notifications()
    assert str(world.retained) in (note[1] or "")

    world.tick()
    assert world.last_pr_record().state == "skipped"
    assert client.blocked_notifications() == [note]


def test_dirty_worktree_surfaced_in_babysit_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC3: the tick report names the dirty worktree on the tick that found the worker's
    leftovers and on every later tick that refuses it, and nothing is discarded."""
    client = FakeWorkerClient(on_prompt=_dirty)
    world = World(tmp_path, monkeypatch, gh=FakeGh(), client=client)
    leftover = world.retained / "leftover.txt"

    world.tick()
    settle_report = world.tick_report(world.last_pr_record())
    assert "## Uncommitted changes kept for a human" in settle_report
    assert f"PR #{PR_NUMBER}: {world.retained}" in settle_report
    assert "worker_left_uncommitted_changes" in settle_report
    assert leftover.read_text() == "edited, never committed\n"

    world.tick()
    refusal_report = world.tick_report(world.last_pr_record())
    assert f"PR #{PR_NUMBER}: {world.retained}" in refusal_report
    assert "worktree_reuse_not_clean" in refusal_report
    assert leftover.read_text() == "edited, never committed\n"


def test_pr_without_head_commit_is_skipped_not_dispatched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A PR whose head we cannot read has nothing to measure a push against, so no agent
    starts and no attempt is spent."""
    gh = FakeGh()
    client = FakeWorkerClient()
    world = World(tmp_path, monkeypatch, gh=gh, client=client)
    gh.unknown_head = {PR_NUMBER}

    world.tick()

    record = world.last_pr_record()
    assert record.state == "skipped"
    assert record.extra is not None
    assert record.extra["reason"] == "pr_head_unknown"
    assert client.prompts == 0
    assert attempt_count_for_pr(world.history_path, world.job.name, PR_NUMBER) == 0


# -- issue 105: a quota wall, the attempt budget and the recorded outcome ----------------


def _opencode_world(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    numbers: tuple[int, ...] = (PR_NUMBER,),
    **job_overrides: Any,
) -> World:
    return World(
        tmp_path,
        monkeypatch,
        gh=FakeGh(numbers=numbers),
        client=FakeWorkerClient(),
        agent_kind="opencode",
        **job_overrides,
    )


def _extra_of(record: HistoryRecord) -> dict[str, Any]:
    return dict(record.extra or {})


@pytest.mark.parametrize(
    "ending", ["quota_during_wait", "quota_blocked", "quota_settled"]
)
def test_quota_wall_is_recorded_as_quota_exhausted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ending: str
) -> None:
    """Wherever opencode shows the wall (while it works, on a blocked screen, or only after
    the prompt returns), the PR's row names it and the summary says the run failed."""
    world = _opencode_world(tmp_path, monkeypatch)
    world.client.ending = ending

    world.tick()

    record = world.last_pr_record()
    assert record.state == "failed"
    assert _extra_of(record)["reason"] == "quota_exhausted"
    assert "failure marker matched" in _extra_of(record)["error"]
    assert world.summary.startswith("babysit-prs: failed (")
    tail = tmp_reports(world.history_path) / f"{record.run_id}-pr{PR_NUMBER}.tail.txt"
    assert "Free" in tail.read_text()


def test_quota_walls_do_not_use_up_the_attempt_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _opencode_world(tmp_path, monkeypatch)
    world.client.ending = "quota_settled"

    for _ in range(4):
        world.tick(56)
    world.client.ending = "idle"
    world.tick(56)

    assert world.client.prompts == 5
    assert _extra_of(world.last_pr_record())["attempt"] == 0
    assert world.rows("max_attempts_exceeded") == []


def test_no_worker_and_no_message_while_waiting_after_a_quota_wall(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _opencode_world(tmp_path, monkeypatch)
    world.client.ending = "quota_settled"
    walled_at = world.tick()
    sent = len(world.client.notifications)

    for _ in range(3):
        world.tick()

    assert world.client.prompts == 1
    assert len(world.client.notifications) == sent
    # One row per wait, not one per tick.
    waits = world.rows("quota_wait")
    assert [(r.state, _extra_of(r)["trigger"]) for r in waits] == [("skipped", "cron")]
    until = (walled_at + timedelta(minutes=55)).isoformat()
    assert world.summary == f"babysit-prs: skipped (quota_wait until {until})"

    world.tick(56)
    assert world.client.prompts == 2


def test_only_the_first_quota_wall_in_a_row_notifies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _opencode_world(tmp_path, monkeypatch, max_attempts_per_target=10)
    world.client.ending = "quota_settled"

    walled_at = world.tick()
    world.tick(56)

    (first,) = world.wall_notifications()
    until = (walled_at + timedelta(minutes=55)).isoformat()
    assert f"no worker before {until}" in (first[1] or "")

    world.client.ending = "idle"
    world.tick(56)  # a finished run: the outage is over
    world.client.ending = "quota_settled"
    world.tick()

    assert len(world.wall_notifications()) == 2


def test_repeated_quota_wall_with_another_failure_still_notifies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _opencode_world(tmp_path, monkeypatch, numbers=(201, PR_NUMBER))
    world.client.ending = "quota_settled"
    world.tick()
    world.client.endings = ["idle", "quota_settled"]  # 201 pushes nothing, 211 walls

    world.tick(56)

    assert len(world.wall_notifications()) == 2


def test_quota_wall_starts_no_other_worker_in_the_same_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _opencode_world(tmp_path, monkeypatch, numbers=(201, 202, PR_NUMBER))
    world.client.ending = "quota_settled"

    world.tick()

    assert world.client.prompts == 1
    assert world.pr_records(202) == []
    assert world.pr_records(PR_NUMBER) == []
    assert world.summary == (
        "babysit-prs: failed "
        "(enumerated=3, eligible=3, dispatched=1, skipped=2, failed=1)"
    )
    report = world.tick_report(world.last_pr_record(201))
    assert "- **Failed**: 1" in report
    assert "- **Held back (quota)**: 2" in report
    assert "- **Skipped (cap)**: 0" in report


def test_spent_prs_take_no_worker_slot_and_are_reported_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    spent = (201, 202, 203)
    world = _opencode_world(tmp_path, monkeypatch, numbers=spent)
    for _ in range(3):
        world.tick()
    assert world.client.prompts == 9
    world.gh.numbers = (*spent, PR_NUMBER)

    for _ in range(3):
        world.tick()

    assert [_extra_of(r)["attempt"] for r in world.pr_records()] == [0, 1, 2]
    for number in spent:
        rows = [
            r
            for r in world.pr_records(number)
            if _extra_of(r).get("reason") == "max_attempts_exceeded"
        ]
        assert [(r.state, _extra_of(r)["target"]) for r in rows] == [("skipped", "pr")]
        title = f"herdr-routines: babysit-prs PR #{number} skipped"
        assert [n for n in world.client.notifications if n[0] == title] == [
            (title, "max_attempts_exceeded", "request")
        ]


def test_the_cap_counts_workers_started_not_prs_looked_at(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _opencode_world(
        tmp_path, monkeypatch, numbers=(201, 202, 203, 204), max_workers_per_tick=1
    )
    world.gh.unknown_head = {201}
    world.hold_dirty(202)

    world.tick()

    (agent,) = world.client.started
    assert "-pr203" in agent
    assert world.pr_records(204) == []
    assert "dispatched=1, skipped=3" in world.summary


@pytest.mark.parametrize("why", ["max_attempts_exceeded", "pr_head_unknown"])
def test_manual_run_skip_leaves_the_cron_occurrence_due(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, why: str
) -> None:
    world = World(
        tmp_path,
        monkeypatch,
        gh=FakeGh(),
        client=FakeWorkerClient(),
        t0=datetime(2026, 12, 1, 9, 30, tzinfo=UTC),
        cron="0 * * * *",
        max_attempts_per_target=1,
    )
    if why == "max_attempts_exceeded":
        world.manual_run(world.t0 + timedelta(minutes=1))  # spends the only attempt
    else:
        world.gh.unknown_head = {PR_NUMBER}
    world.manual_run(world.t0 + timedelta(minutes=31))  # 10:01
    assert _extra_of(world.last_pr_record())["reason"] == why

    world.tick(32)  # 10:02

    triggers = [
        _extra_of(r).get("trigger") for r in world.records() if r.state == "running"
    ]
    assert triggers[-1] == "cron"


def test_summary_and_record_both_say_failed_when_one_worker_of_two_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gh = FakeGh(numbers=(201, PR_NUMBER))

    def push_201(cwd: str) -> None:
        if cwd.endswith("autofix-pr201"):
            gh.pushed.add(201)

    world = World(
        tmp_path, monkeypatch, gh=gh, client=FakeWorkerClient(on_prompt=push_201)
    )

    world.tick()

    assert world.summary == (
        "babysit-prs: failed "
        "(enumerated=2, eligible=2, dispatched=2, skipped=0, failed=1)"
    )
    aggregate = world.records()[-1]
    assert aggregate.state == "failed"
    assert _extra_of(aggregate)["failed"] == 1


def test_blocked_fix_worker_is_recorded_as_blocked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _opencode_world(tmp_path, monkeypatch)
    world.client.ending = "blocked"

    world.tick()

    record = world.last_pr_record()
    assert record.state == "failed"
    assert _extra_of(record)["reason"] == "blocked"
    assert _extra_of(record)["final_agent_status"] == "blocked"


def _pr_numbers(client: FakeWorkerClient) -> list[int]:
    return [int(m[1]) for name in client.started if (m := re.search(r"-pr(\d+)", name))]


def test_a_walled_pr_lets_the_next_one_go_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _opencode_world(tmp_path, monkeypatch, numbers=(201, 202))
    world.client.marker_on = {201}

    world.tick()
    assert _pr_numbers(world.client) == [201]
    world.tick(56)

    assert _pr_numbers(world.client)[1] == 202


def test_a_wall_is_forgotten_only_after_another_pr_has_had_a_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Runs further apart than the memory, one worker each: a PR that always matches
    comes back every other run, never every run."""
    world = _opencode_world(
        tmp_path, monkeypatch, numbers=(201, 202), max_workers_per_tick=1
    )
    world.client.marker_on = {201}

    world.tick()
    world.tick(25 * 60)
    world.tick(25 * 60)

    assert _pr_numbers(world.client) == [201, 202, 201]


def test_two_prs_that_always_match_do_not_starve_the_third(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _opencode_world(
        tmp_path, monkeypatch, numbers=(201, 202, 203), max_workers_per_tick=1
    )
    world.client.marker_on = {201, 202}

    for minutes in (1, 56, 56):
        world.tick(minutes)

    assert _pr_numbers(world.client) == [201, 202, 203]


def test_a_quota_streak_notifies_again_once_a_day(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Four PRs that take turns, so none has enough walls to wait a day (issue 117).
    world = _opencode_world(tmp_path, monkeypatch, numbers=(201, 202, 203, 204))
    world.client.ending = "quota_settled"

    for _ in range(25):  # hours 0 to 24
        world.tick(60)

    assert world.client.prompts == 25
    bodies = [body or "" for _, body, _ in world.wall_notifications()]
    assert len(bodies) == 2
    for body in bodies:
        assert "PR #201: failure marker matched: 'Free usage exceeded'" in body


@pytest.mark.parametrize("trigger", ["request", "manual"])
def test_a_run_a_person_asked_for_ignores_the_wait_and_hears_about_the_wall(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, trigger: str
) -> None:
    world = _opencode_world(tmp_path, monkeypatch)
    world.client.ending = "quota_settled"
    walled_at = world.tick()

    world.manual_run(walled_at + timedelta(minutes=5), trigger=trigger)

    assert world.client.prompts == 2
    assert len(world.wall_notifications()) == 2


def test_a_persons_wall_notification_starts_the_quiet_day_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _opencode_world(tmp_path, monkeypatch)
    world.client.ending = "quota_settled"
    world.tick()
    world.manual_run(world.t0 + timedelta(hours=1))
    assert len(world.wall_notifications()) == 2

    world.tick(24 * 60 + 30)  # over a day after the first, under one after the manual

    assert world.client.prompts == 3
    assert len(world.wall_notifications()) == 2


def test_a_wall_hit_by_hand_does_not_cost_the_scheduled_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = World(
        tmp_path,
        monkeypatch,
        gh=FakeGh(),
        client=FakeWorkerClient(),
        t0=datetime(2026, 12, 1, 9, 0, tzinfo=UTC),
        cron="0 10 * * *",
        agent_kind="opencode",
    )
    world.client.ending = "quota_settled"
    world.manual_run(world.t0 + timedelta(minutes=50))  # 09:50
    world.client.ending = "idle"

    world.tick(61)  # 10:01, inside the wait
    assert world.client.prompts == 1
    assert world.summary == (
        "babysit-prs: skipped (quota_wait until 2026-12-01T10:45:00+00:00)"
    )
    world.tick(45)  # 10:46

    assert world.client.prompts == 2
    launches = [
        _extra_of(r).get("trigger")
        for r in world.records()
        if r.state == "running" and "pr_number" not in _extra_of(r)
    ]
    assert launches == ["manual", "cron"]


def test_a_worker_that_pushed_is_done_whatever_its_screen_shows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _opencode_world(tmp_path, monkeypatch, numbers=(201, PR_NUMBER))
    world.client.marker_on = {201}

    def push_201(cwd: str) -> None:
        if cwd.endswith("autofix-pr201"):
            world.gh.pushed.add(201)

    world.client.on_prompt = push_201

    world.tick()

    assert world.client.prompts == 2
    record = world.last_pr_record(201)
    assert record.state == "done"
    assert "reason" not in _extra_of(record)
    assert world.wall_notifications() == []


def test_a_marker_explains_a_settled_worker_that_proved_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _opencode_world(tmp_path, monkeypatch)
    world.client.ending = "quota_settled"

    world.tick()

    record = world.last_pr_record()
    assert record.state == "failed"
    extra = _extra_of(record)
    assert extra["reason"] == "quota_exhausted"
    assert "failure marker matched: 'Free usage exceeded'" in extra["error"]
    assert extra["final_agent_status"] == "idle"
    assert extra["worktree_path"] == str(world.retained)
    assert _verify_by_gate(record)["pushed_or_replied"] == (
        False,
        "worker_pushed_nothing",
    )


def test_a_walled_worker_that_left_edits_still_has_them_named(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _opencode_world(tmp_path, monkeypatch)
    world.client.ending = "quota_settled"
    world.client.on_prompt = _dirty

    world.tick()

    assert _extra_of(world.last_pr_record())["reason"] == "quota_exhausted"
    (note,) = world.client.blocked_notifications()
    assert f"uncommitted changes in {world.retained}" in (note[1] or "")
    (wall,) = world.wall_notifications()
    assert str(world.retained) not in (wall[1] or "")


@pytest.mark.parametrize(
    "why", ["max_attempts_exceeded", "pr_head_unknown", "worktree_reuse_not_clean"]
)
def test_the_run_stays_open_while_a_worker_runs_after_a_pr_that_got_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, why: str
) -> None:
    world = _opencode_world(
        tmp_path, monkeypatch, numbers=(201, PR_NUMBER), max_attempts_per_target=1
    )
    if why == "max_attempts_exceeded":
        world.gh.numbers = (201,)
        world.tick()  # spends 201's only attempt
        world.gh.numbers = (201, PR_NUMBER)
    elif why == "pr_head_unknown":
        world.gh.unknown_head = {201}
    else:
        world.hold_dirty(201)
    open_while_working: list[bool] = []
    told_while_working: list[str] = []

    def look(cwd: str) -> None:
        told_while_working.extend(
            t for t, _, _ in world.client.notifications if "PR #201" in t
        )
        run = open_run(world.records())
        now = world.t0 + timedelta(minutes=world.minutes)
        open_while_working.append(
            run is not None and not is_stale(world.job, run, now=now)
        )

    world.client.on_prompt = look

    world.tick()

    assert open_while_working == [True]
    # Row and message go out as the PR is found (issue 113). The row is first, so a run
    # that dies here tells nobody twice.
    assert len(told_while_working) == (0 if why == "pr_head_unknown" else 1)
    assert [_extra_of(r)["pr_number"] for r in world.rows(why)] == [201]


# -- issue 109: the fallback model after a quota wall ----------------------------------


def _two_model_world(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, **job_overrides: Any
) -> World:
    return _opencode_world(
        tmp_path,
        monkeypatch,
        model="vendor/first",
        fallback_model="vendor/second",
        notify_policy="always",
        **job_overrides,
    )


def _on_prompt_number(world: World, **acts: Callable[[str], None]) -> None:
    """`p2=act` runs `act(cwd)` while the run's second prompt is out."""

    def on_prompt(cwd: str) -> None:
        if (act := acts.get(f"p{world.client.prompts}")) is not None:
            act(cwd)

    world.client.on_prompt = on_prompt


def _push(world: World) -> Callable[[str], None]:
    def push(cwd: str) -> None:
        world.gh.head = SHA_AFTER

    return push


@pytest.mark.parametrize(
    "ending", ["quota_during_wait", "quota_blocked", "quota_settled"]
)
def test_a_walled_fix_worker_is_followed_by_one_on_the_fallback_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ending: str
) -> None:
    world = _two_model_world(tmp_path, monkeypatch)
    world.client.endings = [ending]
    _on_prompt_number(world, p2=_push(world))

    world.tick()

    (record,) = world.pr_records()
    assert record.state == "done"
    assert _extra_of(record)["fallback_model"] == "vendor/second"
    assert "reason" not in _extra_of(record)
    assert world.client.models == ["vendor/first", "vendor/second"]
    assert [n[1] for n in world.client.notifications] == [
        "via fallback_model=vendor/second"
    ]
    world.tick()
    assert world.rows("quota_wait") == []


def test_a_second_wall_gives_one_row_and_starts_the_wait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _two_model_world(tmp_path, monkeypatch)
    world.client.ending = "quota_settled"

    world.tick()

    (record,) = world.pr_records()
    assert _extra_of(record)["reason"] == "quota_exhausted"
    assert _extra_of(record)["fallback_model"] == "vendor/second"
    world.tick()
    assert world.client.prompts == 2
    assert len(world.rows("quota_wait")) == 1


def test_a_killed_worker_whose_fallback_pushed_is_done_despite_its_marker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _two_model_world(tmp_path, monkeypatch)
    world.client.endings = ["quota_during_wait", "quota_settled"]
    _on_prompt_number(world, p2=_push(world))

    world.tick()

    (record,) = world.pr_records()
    assert record.state == "done"
    assert _extra_of(record)["fallback_model"] == "vendor/second"


def test_a_walled_worker_that_already_pushed_gets_no_second_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _two_model_world(tmp_path, monkeypatch)
    world.client.ending = "quota_settled"
    _on_prompt_number(world, p1=_push(world))

    world.tick()

    (record,) = world.pr_records()
    assert record.state == "done"
    assert "fallback_model" not in _extra_of(record)
    assert world.client.prompts == 1


def test_the_fallback_runs_in_the_worktree_the_first_worker_left_dirty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _two_model_world(tmp_path, monkeypatch)
    world.client.endings = ["quota_during_wait"]

    def finish(cwd: str) -> None:
        (Path(cwd) / "leftover.txt").unlink()
        world.gh.head = SHA_AFTER

    _on_prompt_number(world, p1=_dirty, p2=finish)

    world.tick()

    (record,) = world.pr_records()
    assert record.state == "done"
    assert world.client.prompts == 2


def test_a_fallback_that_ends_badly_records_its_own_reason_and_no_wait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _two_model_world(tmp_path, monkeypatch)
    world.client.endings = ["quota_during_wait", "blocked"]
    monkeypatch.setitem(_ENDINGS, "blocked", ("blocked", None))

    world.tick()

    (record,) = world.pr_records()
    assert _extra_of(record)["reason"] == "blocked"
    assert _extra_of(record)["fallback_model"] == "vendor/second"
    assert attempt_count_for_pr(world.history_path, world.job.name, PR_NUMBER) == 1
    world.tick()
    assert world.rows("quota_wait") == []


# -- issue 113: how a PR run's endings are told --------------------------------------------


class _DownGh(FakeGh):
    """A GitHub that stops answering one call while `down` names it."""

    down: str | None = None

    def _open_prs(self) -> tuple[PullRequestDetail, ...]:
        if self.down == "open_prs":
            raise GitHubError("HTTP 502")
        return super()._open_prs()


def _told(world: World, body: str) -> int:
    return sum((n[1] or "") == body for n in world.client.notifications)


def test_prs_that_cannot_be_listed_fail_the_run_and_are_told_once_while_it_lasts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An empty list would read as a healthy run with nothing to fix."""
    gh = _DownGh(numbers=())
    world = World(tmp_path, monkeypatch, gh=gh, client=FakeWorkerClient())
    gh.down = "open_prs"

    world.tick()
    world.tick()

    failed = world.rows("pr_list_failed")
    assert [r.state for r in failed] == ["failed", "failed"]
    assert _told(world, "pr_list_failed") == 1

    gh.down = None
    world.tick()
    gh.down = "open_prs"
    world.tick()

    assert _told(world, "pr_list_failed") == 2


def test_a_person_hears_of_an_outage_the_tick_already_told(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gh = _DownGh(numbers=())
    world = World(tmp_path, monkeypatch, gh=gh, client=FakeWorkerClient())
    gh.down = "open_prs"
    at = world.tick()

    world.manual_run(at + timedelta(minutes=1), trigger="request")

    assert _told(world, "pr_list_failed") == 2


def _no_network(job: Job) -> Path:
    raise RuntimeError("fatal: unable to access the remote")


def test_a_sync_that_keeps_failing_is_told_once_a_day(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = World(tmp_path, monkeypatch, gh=FakeGh(), client=FakeWorkerClient())
    patch_dispatch(monkeypatch, "ensure_repo", _no_network)

    told = []
    for minutes in (1, 1, 24 * 60):
        world.tick(minutes)
        told.append(len(world.client.notifications))

    assert len(world.rows("repo_sync_failed")) == 3
    assert told == [1, 1, 2]


def test_a_failed_sync_and_a_list_github_does_not_answer_are_one_outage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gh = _DownGh(numbers=())
    world = World(tmp_path, monkeypatch, gh=gh, client=FakeWorkerClient())
    gh.down = "open_prs"

    for sync in (_no_network, lambda job: job.repo, _no_network):
        patch_dispatch(monkeypatch, "ensure_repo", sync)
        world.tick()

    failed = [r for r in world.records() if r.state == "failed"]
    assert [(r.extra or {}).get("reason") for r in failed] == [
        "repo_sync_failed",
        "pr_list_failed",
        "repo_sync_failed",
    ]
    assert len(world.client.notifications) == 1


def test_a_network_that_drops_between_two_prs_is_still_told_by_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PR 202's row names the reason, the closing message of that run does not."""
    world = World(
        tmp_path,
        monkeypatch,
        gh=FakeGh(numbers=(201, 202)),
        client=FakeWorkerClient(),
        max_workers_per_tick=2,
    )

    def until_a_worker_ran(job: Job) -> Path:
        return _no_network(job) if world.client.prompts else job.repo

    patch_dispatch(monkeypatch, "ensure_repo", until_a_worker_ran)
    world.tick()
    patch_dispatch(monkeypatch, "ensure_repo", _no_network)
    world.tick(30)
    world.tick(30)

    assert _extra_of(world.last_pr_record(202))["reason"] == "repo_sync_failed"
    assert _told(world, "repo_sync_failed") == 1


def test_a_wall_recorded_by_a_run_that_was_killed_is_still_told(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its only message is that it went stale."""
    world = _opencode_world(tmp_path, monkeypatch, max_attempts_per_target=10)
    at = world.t0 + timedelta(minutes=1)
    row = partial(HistoryRecord, ts=at, job=world.job.name, run_id="killed")
    wall = HistoryExtra(pr_number=299, reason="quota_exhausted", attempt=0)
    append(world.history_path, row(state="running", extra={"trigger": "cron"}))
    append(world.history_path, row(state="failed", extra=wall))
    world.client.ending = "quota_settled"

    world.tick(200)
    world.tick(60)

    assert len(world.rows("stale_running_record")) == 1
    assert len(world.wall_notifications()) == 1


def test_a_report_left_by_an_earlier_pass_is_not_this_workers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An occurrence served again has the same run_id, and so the same report path."""
    world = World(tmp_path, monkeypatch, gh=FakeGh(), client=FakeWorkerClient())
    occurrence = (world.t0 + timedelta(minutes=1)).replace(second=0)
    run_id = make_run_id(world.job.name, occurrence)
    leftover = tmp_reports(world.history_path) / f"auto-fix-{run_id}-pr{PR_NUMBER}.md"
    leftover.parent.mkdir(parents=True, exist_ok=True)
    leftover.write_text("from the first pass\n")

    world.tick()

    record = world.last_pr_record()
    assert record.run_id == run_id
    assert _extra_of(record)["report_written"] is False
    assert leftover.with_suffix(".earlier.md").read_text() == "from the first pass\n"


def test_a_repeated_quota_wall_that_left_edits_still_names_the_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _opencode_world(tmp_path, monkeypatch, max_attempts_per_target=10)
    world.client.ending = "quota_settled"
    world.client.on_prompt = _dirty
    world.tick()
    (world.retained / "leftover.txt").unlink()

    world.tick(56)

    named = world.client.blocked_notifications()
    assert [str(world.retained) in (n[1] or "") for n in named] == [True, True]


def test_edits_left_by_a_worker_the_wall_killed_are_told_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A killed worker runs no settle gate, so nothing else would name the tree."""
    world = _opencode_world(tmp_path, monkeypatch, max_attempts_per_target=10)
    world.client.ending = "quota_during_wait"
    world.client.on_prompt = _dirty

    world.tick()

    (note,) = world.client.blocked_notifications()
    assert str(world.retained) in (note[1] or "")

    world.tick(56)

    assert world.last_pr_record().state == "skipped"
    assert world.client.blocked_notifications() == [note]


def test_a_tree_is_named_as_soon_as_its_row_is_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A run that dies on a later PR has no closing message, and the row already says the
    tree was told about."""
    world = World(
        tmp_path,
        monkeypatch,
        gh=FakeGh(numbers=(201, 202)),
        client=FakeWorkerClient(),
        max_workers_per_tick=2,
    )
    world.client.endings = ["blocked"]
    world.client.on_prompt = _dirty

    def ensure_repo_until_a_worker_ran(job: Job) -> Path:
        if world.client.prompts:
            raise ValueError("dispatch blew up")
        return job.repo

    patch_dispatch(monkeypatch, "ensure_repo", ensure_repo_until_a_worker_ran)
    world.tick()
    tree = _extra_of(world.last_pr_record(201))["worktree_path"]
    world.client.on_prompt = None
    patch_dispatch(monkeypatch, "ensure_repo", lambda job: job.repo)
    world.tick()

    assert world.last_pr_record(201).state == "skipped"
    (note,) = (n for n in world.client.notifications if tree in (n[1] or ""))
    assert "PR #201 blocked" in note[0]


def test_the_runs_final_row_names_its_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = World(tmp_path, monkeypatch, gh=FakeGh(), client=FakeWorkerClient())

    world.tick()

    final = world.records()[-1]
    assert final.extra is not None
    assert final.extra["report"] == str(
        tmp_reports(world.history_path) / f"{final.run_id}.md"
    )
    assert final.extra["trigger"] == "cron"


def test_edits_made_after_a_walled_worker_left_the_tree_clean_are_told(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _opencode_world(tmp_path, monkeypatch, max_attempts_per_target=10)
    _dirty(str(world.retained))
    world.tick()  # refused and told
    (world.retained / "leftover.txt").unlink()
    world.client.ending = "quota_during_wait"
    world.tick()  # the wall kills the worker; the tree stays clean
    _dirty(str(world.retained))

    world.tick(56)

    assert world.last_pr_record().state == "skipped"
    assert len(world.client.blocked_notifications()) == 2


def test_a_killed_workers_row_survives_a_tree_git_cannot_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _opencode_world(tmp_path, monkeypatch)
    world.client.ending = "quota_during_wait"
    real_run = subprocess.run

    def stall_git_status(args: Any, *rest: Any, **kwargs: Any) -> Any:
        if "status" in args:
            raise subprocess.TimeoutExpired(args, 15)
        return real_run(args, *rest, **kwargs)

    # From the worker's prompt on, so that the reuse check before it still answers.
    world.client.on_prompt = lambda cwd: monkeypatch.setattr(
        subprocess, "run", stall_git_status
    )

    world.tick()

    record = world.last_pr_record()
    assert record.state == "failed"
    assert _extra_of(record)["attempt"] == 0


def test_a_busy_checkout_after_a_skipped_pr_leaves_the_occurrence_owed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = World(
        tmp_path,
        monkeypatch,
        gh=FakeGh(numbers=(201, 202)),
        client=FakeWorkerClient(),
        t0=datetime(2026, 1, 1, 2, 59, tzinfo=UTC),
        cron="0 3 * * *",
        max_attempts_per_target=1,
    )
    # PR 201 has had its one attempt, so the run skips it with a row of its own.
    spent = HistoryExtra(pr_number=201, attempt=0, target="pr")
    append(
        world.history_path,
        HistoryRecord.new(
            ts=world.t0,
            job=world.job.name,
            state="failed",
            run_id="earlier",
            extra=spent,
        ),
    )
    syncs: list[Job] = []

    def busy_for_the_second_sync(job: Job) -> Path:
        syncs.append(job)
        # The first sync is the gate's, the second is for PR 202's worker.
        if len(syncs) == 2:
            raise CheckoutBusy("held by another dispatch")
        return job.repo

    patch_dispatch(monkeypatch, "ensure_repo", busy_for_the_second_sync)

    world.tick()
    assert _extra_of(world.records()[-1])["reason"] == "checkout_busy"
    assert world.client.started == []

    world.tick()

    (worker,) = world.client.started
    assert "-pr202-" in worker


# -- issue 117: a target that keeps hitting the quota wall is tried once a day ------------


def _eight_walls(world: World) -> None:
    """The lone PR hits the wall on 8 hourly runs."""
    world.client.ending = "quota_settled"
    for _ in range(8):
        world.tick(60)
    assert world.client.prompts == 8


def test_a_pr_that_always_matches_is_tried_hourly_eight_times_then_once_a_day(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Beside a PR that finishes on every run, so the queue forgets each day-old wall."""
    world = _opencode_world(
        tmp_path, monkeypatch, numbers=(201, PR_NUMBER), max_attempts_per_target=100
    )
    world.client.marker_on = {201}

    def push(cwd: str) -> None:
        if cwd == str(world.retained):
            world.gh.heads[PR_NUMBER] = f"sha-{world.client.prompts}"

    world.client.on_prompt = push
    tried_at: list[int] = []
    for minutes in [60] * 8 + [6 * 60] * 28:  # 8 hours, then a week
        before = _pr_numbers(world.client).count(201)
        world.tick(minutes)
        if _pr_numbers(world.client).count(201) > before:
            tried_at.append(world.minutes // 60)

    assert tried_at == [*range(1, 9), *range(32, 8 + 7 * 24 + 1, 24)]
    assert {r.state for r in world.pr_records(PR_NUMBER)} == {"done"}
    # Every run but the first, where PR 201 went first and its wall held the other back.
    assert len(world.pr_records(PR_NUMBER)) == 35
    bodies = [body or "" for _, body, _ in world.wall_notifications()]
    assert len(bodies) == 1 + 7  # the first, then one for each daily try
    assert all("PR #201: failure marker matched" in body for body in bodies)


def test_a_waiting_pr_takes_no_slot_and_the_report_counts_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _opencode_world(tmp_path, monkeypatch, max_workers_per_tick=1)
    _eight_walls(world)
    world.gh.numbers = (201, PR_NUMBER)
    # A later wall sorts PR 201 behind the waiting one.
    append(
        world.history_path,
        HistoryRecord(
            ts=world.t0 + timedelta(minutes=world.minutes + 1),
            job=world.job.name,
            state="failed",
            run_id="earlier",
            extra=HistoryExtra(pr_number=201, reason="quota_exhausted", attempt=0),
        ),
    )
    world.client.ending = "idle"

    world.tick(60)

    assert _pr_numbers(world.client)[8:] == [201]
    assert "dispatched=1, skipped=1" in world.summary
    report = world.tick_report(world.last_pr_record(201))
    assert "- **Waiting a day (quota)**: 1" in report
    assert f"- PR #{PR_NUMBER}: ci_failure" in report


def test_a_worker_that_ends_without_a_wall_brings_back_the_hourly_tries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _opencode_world(tmp_path, monkeypatch)
    _eight_walls(world)
    world.tick(60)
    assert world.client.prompts == 8

    world.client.ending = "idle"  # pushes nothing: failed, for another reason
    world.tick(23 * 60)
    assert world.client.prompts == 9
    world.client.ending = "quota_settled"
    for _ in range(3):
        world.tick(60)

    assert world.client.prompts == 12


def test_rows_that_end_no_worker_neither_count_as_a_wall_nor_reset_the_count(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _opencode_world(tmp_path, monkeypatch, max_attempts_per_target=100)
    world.client.ending = "quota_settled"
    for _ in range(4):
        world.tick(60)
    row = partial(
        HistoryRecord,
        ts=world.t0 + timedelta(minutes=world.minutes + 1),
        job=world.job.name,
        run_id="killed",
    )
    about_pr = HistoryExtra(pr_number=PR_NUMBER)
    append(world.history_path, row(state="running", extra=about_pr))
    append(world.history_path, row(state="skipped", extra=about_pr))
    append(world.history_path, row(state="interrupted_unknown", extra=about_pr))
    append(world.history_path, row(state="interrupted_unknown"))  # ends that run

    for _ in range(4):
        world.tick(60)
    assert world.client.prompts == 8
    for _ in range(4):
        world.tick(60)

    assert world.client.prompts == 8


@pytest.mark.parametrize("trigger", ["request", "manual"])
def test_a_run_a_person_asked_for_tries_a_waiting_pr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, trigger: str
) -> None:
    world = _opencode_world(tmp_path, monkeypatch)
    _eight_walls(world)
    now = world.tick(60)
    assert world.client.prompts == 8

    world.manual_run(now + timedelta(minutes=5), trigger=trigger)

    assert world.client.prompts == 9


def test_every_pr_is_tried_within_a_day_of_the_end_of_a_long_outage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _opencode_world(tmp_path, monkeypatch, numbers=(201, 202, 203))
    world.client.ending = "quota_settled"
    for _ in range(3 * 24):
        world.tick(60)
    during = world.client.prompts

    world.client.ending = "idle"
    for _ in range(24):
        world.tick(60)

    assert set(_pr_numbers(world.client)[during:]) == {201, 202, 203}


# -- issue 121: a launch that starts no agent costs no attempt, and has its own limit ------

# What herdr 0.9.5 answers for a binary that does not exist, or that exits at once.
START_TIMEOUT = (
    'herdr server error running agent start: {"code":"timeout",'
    '"message":"timed out waiting for agent startup"}'
)


class _LaunchClient(FakeWorkerClient):
    """No agent starts while `broken`, nor ever for a PR in `broken_for`."""

    def __init__(self, on_prompt: Callable[[str], None] | None = None) -> None:
        super().__init__(on_prompt)
        self.broken = False
        self.broken_for: set[int] = set()
        self.launches: list[int] = []

    def agent_start(self, **kwargs: Any) -> None:
        number = re.search(r"-pr(\d+)", kwargs["name"])
        assert number is not None
        self.launches.append(int(number[1]))
        if self.broken or self.launches[-1] in self.broken_for:
            raise HerdrCliError(START_TIMEOUT, exit_code=1)
        super().agent_start(**kwargs)


def _launch_world(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    numbers: tuple[int, ...] = (PR_NUMBER,),
    **job_overrides: Any,
) -> tuple[World, _LaunchClient]:
    """Told as `babysit-prs` is: failures and findings, not every quiet run."""
    client = _LaunchClient()
    world = World(
        tmp_path,
        monkeypatch,
        gh=FakeGh(numbers=numbers),
        client=client,
        **{"notify_policy": "on-finding", **job_overrides},
    )
    return world, client


def _hourly(world: World, hours: int) -> None:
    for _ in range(hours):
        world.tick(60)


def _titled(world: World, ending: str) -> list[str]:
    """The bodies of the messages whose title ends so."""
    return [b or "" for t, b, _ in world.client.notifications if t.endswith(ending)]


def _attempts(world: World) -> list[int]:
    """The `attempt` of each worker whose agent started."""
    return [
        _extra_of(r)["attempt"]
        for r in world.pr_records()
        if r.state in ("done", "failed")
        and _extra_of(r).get("reason") != "agent_start_failed"
    ]


def test_a_pr_whose_launches_failed_keeps_all_its_attempts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world, client = _launch_world(tmp_path, monkeypatch)
    client.broken = True
    _hourly(world, 23)
    assert len(client.launches) == 23

    client.broken = False  # and each worker pushes nothing
    _hourly(world, 6)

    assert _attempts(world) == [0, 1, 2]
    assert len(world.rows("max_attempts_exceeded")) == 1
    assert world.rows("launch_limit_reached") == []


def test_a_pr_whose_launches_keep_failing_is_stopped_with_one_row_and_one_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world, client = _launch_world(tmp_path, monkeypatch)
    client.broken = True
    _hourly(world, 25)
    about_pr, told = world.pr_records(), list(client.notifications)

    _hourly(world, 5)

    assert len(client.launches) == 24
    (row,) = world.rows("launch_limit_reached")
    assert (row.state, _extra_of(row)["pr_number"]) == ("skipped", PR_NUMBER)
    assert _extra_of(row)["attempt"] == 0
    assert _extra_of(row)["error"] == f"agent_start_failed: {START_TIMEOUT}"
    (body,) = _titled(world, f"PR #{PR_NUMBER} given up")
    assert "24 launches in a row started no agent" in body
    assert "last: agent_start_failed" in body
    assert "`herdr-routines run babysit-prs`" in body
    assert "at most 3 per run: repeat it" in body
    assert world.pr_records() == about_pr
    assert client.notifications == told
    report = world.tick_report(world.records()[-1])
    assert "- **Stopped (launches)**: 1" in report


def test_a_fault_of_12_hours_costs_a_pr_nothing_and_is_told_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world, client = _launch_world(tmp_path, monkeypatch)
    client.broken = True
    for _ in range(24):
        world.tick(30)
    assert len(client.launches) == 12
    (body,) = _titled(world, "babysit-prs failed")
    assert f"PR #{PR_NUMBER}: agent_start_failed, no agent started" in body
    assert len(client.notifications) == 1

    client.broken = False
    world.tick(30)
    world.tick(30)

    assert _attempts(world)[0] == 0
    assert world.rows("launch_limit_reached") == []


def test_a_run_a_person_asked_for_brings_back_a_stopped_pr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world, client = _launch_world(tmp_path, monkeypatch)
    client.broken = True
    _hourly(world, 25)
    failures = len(_titled(world, "babysit-prs failed"))

    world.manual_run(world.t0 + timedelta(minutes=world.minutes + 5))
    assert len(client.launches) == 25
    assert len(_titled(world, "babysit-prs failed")) == failures + 1
    told = list(client.notifications)
    _hourly(world, 3)
    assert len(client.launches) == 25
    assert client.notifications == told
    assert len(world.rows("launch_limit_reached")) == 1

    client.broken = False
    world.manual_run(world.t0 + timedelta(minutes=world.minutes + 5))
    assert _attempts(world) == [0]
    world.tick(60)

    assert _attempts(world) == [0, 1]


def test_a_persons_run_has_the_stopped_prs_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world, client = _launch_world(
        tmp_path, monkeypatch, numbers=(201, PR_NUMBER), max_workers_per_tick=1
    )
    client.broken_for = {PR_NUMBER}
    world.gh.numbers = (PR_NUMBER,)
    _hourly(world, 25)
    world.gh.numbers = (201, PR_NUMBER)
    client.broken_for = set()

    world.manual_run(world.t0 + timedelta(minutes=world.minutes + 5))

    assert client.launches[24:] == [PR_NUMBER]


def test_an_agent_that_starts_begins_the_count_of_failed_launches_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world, client = _launch_world(tmp_path, monkeypatch, max_attempts_per_target=9)
    client.broken = True
    _hourly(world, 25)
    client.broken = False
    world.manual_run(world.t0 + timedelta(minutes=world.minutes + 5))
    client.broken = True

    _hourly(world, 24)
    assert len(client.launches) == 24 + 1 + 24
    assert len(world.rows("launch_limit_reached")) == 1
    _hourly(world, 2)

    assert len(client.launches) == 24 + 1 + 24
    assert len(world.rows("launch_limit_reached")) == 2
    assert len(_titled(world, "given up")) == 2


def test_a_pr_that_cannot_get_a_worktree_lets_the_next_one_go_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world, client = _launch_world(
        tmp_path, monkeypatch, numbers=(201, PR_NUMBER), max_workers_per_tick=1
    )
    _git("branch", "-D", _branch_of(201), cwd=world.repo)

    world.tick(60)
    assert _extra_of(world.last_pr_record(201))["reason"] == "worktree_creation_failed"
    assert client.launches == []
    world.tick(60)

    assert client.launches == [PR_NUMBER]


def test_two_faults_weeks_apart_do_not_add_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world, client = _launch_world(tmp_path, monkeypatch)
    client.broken = True
    _hourly(world, 13)
    world.tick(21 * 24 * 60)
    _hourly(world, 12)

    assert len(client.launches) == 26
    assert world.rows("launch_limit_reached") == []


def test_a_run_whose_other_worker_finished_tells_although_the_launch_failure_was_told(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world, client = _launch_world(tmp_path, monkeypatch, numbers=(201,))
    client.broken_for = {201}
    client.on_prompt = lambda cwd: world.gh.pushed.add(PR_NUMBER)
    _hourly(world, 2)
    assert len(_titled(world, "babysit-prs failed")) == 1
    world.gh.numbers = (201, PR_NUMBER)

    world.tick(60)

    assert world.last_pr_record().state == "done"
    assert client.launches.count(201) == 3
    assert len(_titled(world, "babysit-prs failed")) == 2


def test_a_pr_that_failed_launches_had_spent_comes_back_and_is_reported_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The rows on disk from before failed launches stopped counting."""
    world, client = _launch_world(tmp_path, monkeypatch)
    old = partial(HistoryRecord, job=world.job.name)
    for hours in (6, 5, 4):
        extra = HistoryExtra(pr_number=PR_NUMBER, reason="agent_start_failed")
        at = world.t0 - timedelta(hours=hours)
        append(
            world.history_path,
            old(ts=at, state="failed", run_id=f"old-{hours}", extra=extra),
        )
    extra = HistoryExtra(pr_number=PR_NUMBER, reason="max_attempts_exceeded")
    at = world.t0 - timedelta(hours=3)
    append(world.history_path, old(ts=at, state="skipped", run_id="old", extra=extra))

    _hourly(world, 6)

    assert client.launches == [PR_NUMBER] * 3
    assert len(world.rows("max_attempts_exceeded")) == 2  # the old one, and one new
    assert len(_titled(world, f"PR #{PR_NUMBER} skipped")) == 1


def test_a_pr_that_meets_walls_and_failed_launches_in_turn_is_tried_once_a_day(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world, client = _launch_world(
        tmp_path, monkeypatch, agent_kind="opencode", max_attempts_per_target=100
    )
    client.ending = "quota_settled"
    launched_at: list[int] = []
    for hour in range(48):
        before = len(client.launches)
        client.broken = before % 2 == 1
        world.tick(60)
        if len(client.launches) > before:
            launched_at.append(hour)

    # Walls at the even hours, the 8th at hour 14. A day later the launch fails, so it is
    # tried again an hour after, and that wall starts the next wait.
    assert launched_at == [*range(15), 38, 39]


def test_an_agent_that_started_and_took_no_input_costs_an_attempt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world, client = _launch_world(tmp_path, monkeypatch, start_timeout_ms=0)
    monkeypatch.setattr(client, "agent_interactive_ready", lambda target: False)

    _hourly(world, 5)

    assert client.launches == [PR_NUMBER] * 3
    assert len(world.rows("agent_not_interactive")) == 3
    assert len(world.rows("max_attempts_exceeded")) == 1


def test_a_pr_that_never_gets_a_worktree_does_not_hold_back_a_walled_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world, client = _launch_world(
        tmp_path, monkeypatch, agent_kind="opencode", max_workers_per_tick=1
    )
    _git("branch", "-D", _branch_of(201), cwd=world.repo)
    client.ending = "quota_settled"
    world.tick(60)
    client.ending = "idle"
    world.gh.numbers = (201, PR_NUMBER)

    _hourly(world, 2)

    assert _extra_of(world.last_pr_record(201))["reason"] == "worktree_creation_failed"
    assert client.launches == [PR_NUMBER, PR_NUMBER]


def test_a_persons_run_has_a_stopped_pr_first_although_it_met_a_wall_that_day(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world, client = _launch_world(
        tmp_path, monkeypatch, agent_kind="opencode", max_workers_per_tick=1
    )
    client.ending = "quota_settled"
    world.tick()
    client.broken = True
    for _ in range(24):  # 22 hours, so the wall is still remembered
        world.tick(55)
    assert len(client.launches) == 25
    client.broken, client.ending = False, "idle"
    world.gh.numbers = (201, PR_NUMBER)

    world.manual_run(world.t0 + timedelta(minutes=world.minutes + 5))

    assert client.launches[25:] == [PR_NUMBER]


def test_an_agent_that_starts_clears_a_failed_launch_but_not_an_earlier_wall(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world, client = _launch_world(
        tmp_path,
        monkeypatch,
        numbers=(201,),
        agent_kind="opencode",
        max_workers_per_tick=1,
    )
    client.endings = ["quota_settled"]
    world.tick(60)
    client.broken = True
    world.tick(60)
    client.broken = False
    world.tick(60)
    assert _extra_of(world.last_pr_record(201))["reason"] == "worker_pushed_nothing"
    world.gh.numbers = (201, PR_NUMBER)

    world.tick(60)

    assert client.launches == [201, 201, 201, PR_NUMBER]


# -- issue 128: a worker that is killed with the tick uses up an attempt of its PR ------


class _TickKilled(BaseException):
    """The tick's process dies: no `except Exception` runs, and its locks are released."""


class _KillingClient(_LaunchClient):
    """The worker of a PR in `kills` gets the tick killed. Its agent dies too, unless
    `outlives`: then herdr goes on reporting it as working."""

    def __init__(self) -> None:
        super().__init__()
        self.kills: set[int] = set()
        self.outlives = False

    def agent_prompt_wait_with_watchdog(self, **kwargs: Any) -> str:
        status = super().agent_prompt_wait_with_watchdog(**kwargs)
        if self.launches[-1] not in self.kills:
            return status
        if self.outlives:
            self._registered[kwargs["target"]] = "working"
        raise _TickKilled

    def agents_die(self) -> None:
        self._registered.clear()


def _killing_world(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    numbers: tuple[int, ...] = (PR_NUMBER,),
    **job_overrides: Any,
) -> tuple[World, _KillingClient]:
    # The fake client lists no agents to reap after a reboot.
    patch_dispatch(monkeypatch, "system_boot_epoch", lambda: None)
    client = _KillingClient()
    world = World(
        tmp_path,
        monkeypatch,
        gh=FakeGh(numbers=numbers),
        client=client,
        **{"notify_policy": "on-finding", **job_overrides},
    )
    return world, client


def _survive(world: World, hours: int) -> None:
    """The timer goes on after a killed tick. The next one only closes the stale run, so a
    kill every time is one worker in two hours."""
    for _ in range(hours):
        with suppress(_TickKilled):
            world.tick(60)


def test_a_pr_whose_worker_kills_every_tick_is_given_up_and_told_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world, client = _killing_world(tmp_path, monkeypatch)
    client.kills = {PR_NUMBER}
    _survive(world, 7)
    told = list(client.notifications)

    _survive(world, 4)

    assert client.launches == [PR_NUMBER] * 3
    (row,) = world.rows("max_attempts_exceeded")
    assert (row.state, _extra_of(row)["pr_number"]) == ("skipped", PR_NUMBER)
    assert _extra_of(row)["attempt"] == 3
    assert _titled(world, f"PR #{PR_NUMBER} skipped") == ["max_attempts_exceeded"]
    assert client.notifications == told


def test_a_kill_costs_only_the_pr_whose_worker_was_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world, client = _killing_world(tmp_path, monkeypatch, numbers=(201, PR_NUMBER))
    client.kills = {PR_NUMBER}
    _survive(world, 2)
    assert client.launches == [201, PR_NUMBER]
    (finished,) = world.pr_records(201)
    client.kills = set()

    world.tick(60)

    again = world.pr_records(201)
    assert again[0] == finished
    assert [_extra_of(r)["attempt"] for r in again] == [0, 1]
    assert _attempts(world) == [1]


def test_a_killed_worker_begins_the_count_of_failed_launches_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world, client = _killing_world(tmp_path, monkeypatch)
    client.broken = True
    _hourly(world, 23)
    client.broken, client.kills = False, {PR_NUMBER}
    _survive(world, 2)
    client.broken = True

    _hourly(world, 23)

    assert len(client.launches) == 23 + 1 + 23
    assert world.rows("launch_limit_reached") == []


def test_edits_left_by_a_killed_worker_are_told_in_a_tree_that_was_told_before(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world, client = _killing_world(tmp_path, monkeypatch)
    _dirty(str(world.retained))
    world.tick(60)  # refused and told
    (world.retained / "leftover.txt").unlink()
    client.kills = {PR_NUMBER}
    client.on_prompt = _dirty

    _survive(world, 4)

    assert client.launches == [PR_NUMBER]
    assert _extra_of(world.last_pr_record())["reason"] == "worktree_reuse_not_clean"
    assert len(client.blocked_notifications()) == 2


def test_no_second_worker_starts_beside_one_that_outlived_the_tick(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world, client = _killing_world(tmp_path, monkeypatch)
    client.kills, client.outlives = {PR_NUMBER}, True
    _survive(world, 5)
    assert client.launches == [PR_NUMBER]
    assert world.pr_records() == []

    client.agents_die()
    client.kills = set()
    world.tick(60)

    assert client.launches == [PR_NUMBER] * 2
    assert _attempts(world) == [1]


def test_a_result_takes_the_place_of_its_workers_running_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A wall costs nothing and a failure costs one attempt, never two."""
    world, client = _killing_world(tmp_path, monkeypatch, agent_kind="opencode")
    client.endings = ["quota_settled"]

    _hourly(world, 6)

    assert _attempts(world) == [0, 0, 1, 2]
    assert len(world.rows("max_attempts_exceeded")) == 1


@pytest.mark.parametrize("budget", [1, 3])
def test_edits_left_by_a_killed_last_attempt_are_told_with_the_pr_given_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, budget: int
) -> None:
    world, client = _killing_world(
        tmp_path, monkeypatch, max_attempts_per_target=budget
    )
    _hourly(world, budget - 1)
    client.kills, client.on_prompt = {PR_NUMBER}, _dirty
    _survive(world, 3)
    told = list(client.notifications)

    _survive(world, 4)

    assert client.launches == [PR_NUMBER] * budget
    (body,) = _titled(world, f"PR #{PR_NUMBER} skipped")
    assert body == (
        f"max_attempts_exceeded; uncommitted changes in {world.retained}; "
        "rescue or discard by hand"
    )
    (row,) = world.rows("max_attempts_exceeded")
    assert _extra_of(row)["edits_left_in"] == str(world.retained)
    assert client.blocked_notifications() == []
    assert client.notifications == told


def test_edits_already_told_are_not_told_again_when_the_pr_is_given_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world, client = _killing_world(tmp_path, monkeypatch)
    client.kills, client.on_prompt = {PR_NUMBER}, _dirty
    _survive(world, 3)  # refused and told
    assert len(client.blocked_notifications()) == 1

    world.job = replace(world.job, max_attempts_per_target=1)
    world.config = RoutinesConfig(jobs=(world.job,))
    _survive(world, 2)

    assert _titled(world, f"PR #{PR_NUMBER} skipped") == ["max_attempts_exceeded"]
    named = [b for _, b, _ in client.notifications if str(world.retained) in (b or "")]
    assert len(named) == 1


@pytest.mark.parametrize("tree", ["gone", "unreadable"])
def test_a_killed_workers_tree_git_cannot_read_holds_back_no_other_pr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tree: str
) -> None:
    world, client = _killing_world(
        tmp_path, monkeypatch, numbers=(201, PR_NUMBER), max_attempts_per_target=1
    )
    client.kills, client.on_prompt = {201}, _dirty
    _survive(world, 2)
    client.on_prompt = None
    left = world.repo / ".worktrees" / "autofix-pr201"
    assert (left / "leftover.txt").exists()
    if tree == "gone":
        shutil.rmtree(left)
    else:
        (left / ".git").write_text("gitdir: /nowhere\n")

    world.tick(60)

    assert _titled(world, "PR #201 skipped") == ["max_attempts_exceeded"]
    assert client.launches == [201, PR_NUMBER]
    assert _attempts(world) == [0]
