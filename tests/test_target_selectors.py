"""Target selectors (issue 073): code picks what a routine run acts on, and skips the run
when there is nothing. The behaviour tests go through `run_tick` and `cli.main`, so they
fail when the wiring is broken, not only when a selector function is."""

import json
import logging
import subprocess
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml

from herdr_routines import cli, verify
from herdr_routines.config import (
    MULTI_TARGET_SELECTORS,
    IgnoredKey,
    Job,
    RoutinesConfig,
)
from herdr_routines.config_file import (
    VALID_TARGET_SELECTORS,
    ConfigError,
    load_config,
    load_config_dir,
)
from herdr_routines.github import Comment, GitHubError, PullRequestDetail, RealGhClient
from herdr_routines.history import read_job
from herdr_routines.target_selectors import (
    MULTI_TARGET_REGISTRY,
    TARGET_SELECTORS,
    SelectorContext,
    SelectorFailed,
    select_target,
)
from herdr_routines.tick import run_tick
from herdr_routines.validate import check_config
from herdr_routines.verify import VerifyContext
from tests.dispatch_modules import patch_dispatch
from tests.fake_github import FakeGitHub, comment, pr
from tests.test_runner import ScriptedClient
from tests.test_tick import FakeFullClient
from tests.test_tick import make_job as make_tick_job

REVIEW_BODY = "### Code review\n\nNo blocking issues.\n"
COPILOT_QUOTA_NOTICE = "Copilot was unable to review this pull request: quota reached."
PROMPT = (
    "Run /code-review on $ROUTINE_TARGET, write the review JSON to "
    "$ROUTINE_REVIEW_FILE, then write your summary to $ROUTINE_REPORT"
)
REPO_URL = "https://github.com/acme/widgets.git"
REVIEW_HEAD_SHA = "1e5b0da06400c749e4e1771515a747c54bd6b4e1"
REVIEW_SUMMARY = "Found 0 blocking issue(s) and 0 non-blocking note(s)."


@pytest.fixture(autouse=True)
def _isolated_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HERDR_PLUGIN_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr("herdr_routines.runner.ensure_repo", lambda job: job.repo)
    patch_dispatch(monkeypatch, "ensure_repo", lambda job: job.repo)


def _pr(
    number: int,
    *,
    login: str = "alice",
    draft: bool = False,
    labels: tuple[str, ...] | None = (),
) -> PullRequestDetail:
    return pr(number, author=login, draft=draft, labels=labels)


def _raw_pr(
    number: int,
    *,
    login: str = "alice",
    is_bot: bool = False,
    draft: bool = False,
    labels: object = None,
) -> dict[str, object]:
    return {
        "number": number,
        "isDraft": draft,
        "isCrossRepository": False,
        "author": {"login": login, "is_bot": is_bot},
        "labels": [] if labels is None else labels,
    }


def _fresh(author: str = "me", body: str = REVIEW_BODY) -> Comment:
    return comment(author, body, at=datetime.now(UTC) + timedelta(minutes=1))


def _write_review_file(report_path: Path) -> None:
    """Write the review file next to ``report_path``, as the review-gated runner expects."""
    review_path = report_path.with_suffix(".review.json")
    review_path.parent.mkdir(parents=True, exist_ok=True)
    review_path.write_text(
        json.dumps(
            {
                "body": f"### Code review\n\n{REVIEW_SUMMARY}",
                "comments": [],
            }
        )
    )


def FakeSelectorGh(
    prs: list[PullRequestDetail],
    *,
    before: dict[int, list[Comment] | None] | None = None,
    after: dict[int, list[Comment]] | None = None,
    fail: str | None = None,
) -> FakeGitHub:
    """GitHub as the selector and the review_posted gate see it. The first read of a PR's
    reviews (the selector's) returns `before`, later ones (the gate's) return `after`, so
    a test can model "unreviewed, then the agent posted a review". A None in `before`
    is a read that fails."""
    first_reads, later_reads = before or {}, dict(after or {})
    gh = FakeGitHub(login="me", prs=prs, fail={fail} if fail else set())

    def comments(*, owner: str, repo: str, number: int) -> tuple[Comment, ...]:
        first = not any(call[2] == number for call in gh.comment_calls[:-1])
        said = (first_reads if first else later_reads).get(number, [])
        if said is None:
            raise GitHubError(f"could not read the reviews of #{number}")
        return tuple(said)

    def head(*, number: int) -> PullRequestDetail:
        return pr(number, head_sha=REVIEW_HEAD_SHA)

    def post(**review: Any) -> None:
        posted = comment("me", review["body"], at=datetime.now(UTC))
        later_reads.setdefault(review["number"], []).append(posted)

    gh.on |= {
        "comments": comments,
        "pull_request_without_checks": head,
        "pr_review_create": post,
    }
    return gh


def _list_as_gh_does(
    monkeypatch: pytest.MonkeyPatch, gh: FakeGitHub, payload: list[dict[str, object]]
) -> None:
    """Make `gh`'s listing what the real adapter reads from `payload`, the JSON of a
    `gh pr list`. Changing `payload` changes the next listing."""

    def fake_run(
        self: RealGhClient, argv: list[str], *, stdin: str | None = None
    ) -> tuple[int, str, str]:
        return 0, json.dumps(payload), ""

    monkeypatch.setattr(RealGhClient, "_run", fake_run)
    gh.on["open_prs"] = lambda: RealGhClient().open_prs(owner="acme", repo="widgets")


class RecordingClient(FakeFullClient):
    """A herdr fake that records whether anything was spawned and what the agent was sent,
    and writes the report the agent would."""

    def __init__(self, *, report: str = "# ok\n") -> None:
        super().__init__()
        self.report = report
        self.spawned: list[str] = []
        self.prompts: list[str] = []

    def tab_create(self, *, cwd, label=None):
        self.spawned.append("tab_create")
        return super().tab_create(cwd=cwd, label=label)

    def worktree_create(self, *, cwd, branch, base, label=None):
        self.spawned.append("worktree_create")
        return super().worktree_create(cwd=cwd, branch=branch, base=base, label=label)

    def agent_start(self, **kwargs: Any) -> None:
        self.spawned.append("agent_start")
        super().agent_start(**kwargs)

    def agent_prompt_wait(self, *, target, text, timeout_ms):
        self.prompts.append(text)
        status = super().agent_prompt_wait(
            target=target, text=text, timeout_ms=timeout_ms
        )
        report_path = Path(text.rsplit(maxsplit=1)[-1])
        report_path.write_text(self.report)
        _write_review_file(report_path)
        return status


def _git_checkout(path: Path, remote: str = REPO_URL) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    subprocess.run(
        ["git", "-C", str(path), "remote", "add", "origin", remote], check=True
    )
    return path


def _job(tmp_path: Path, **overrides: Any) -> Job:
    """The production shape of the fitted job: a plain `repo:` checkout (origin resolves
    the owner/name), `pick` and `review_posted`."""
    return replace(
        make_tick_job(tmp_path, repo=_git_checkout(tmp_path / "checkout")),
        prompt=PROMPT,
        pick="oldest_unreviewed_pr",
        verify=("review_posted",),
        **overrides,
    )


def _pick_job(tmp_path: Path, **overrides: Any) -> Job:
    """The selector-only shape: `repository` (no checkout needed before `ensure_repo`)
    and `pick: oldest_unreviewed_pr`."""
    return replace(
        make_tick_job(tmp_path),
        repository=REPO_URL,
        pick="oldest_unreviewed_pr",
        **overrides,
    )


def _select(job: Job, gh: FakeGitHub):
    return select_target(SelectorContext(job=job, gh=gh, trusted_review_authors=()))


def _tick_twice(job: Job, client: RecordingClient, history: Path):
    """The first tick registers the job, the second runs it; returns the second's outcome."""
    config = RoutinesConfig(jobs=(job,))
    t0 = datetime.now(UTC).replace(microsecond=0)
    run_tick(config, history, client=client, now=t0)  # type: ignore[arg-type]
    return run_tick(config, history, client=client, now=t0 + timedelta(minutes=1))  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("notify_policy", "notified"),
    [("terminal", False), ("on-failure", False), ("always", True)],
)
def test_selector_no_target_skips_without_spawning(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    notify_policy: str,
    notified: bool,
) -> None:
    gh = FakeSelectorGh([_pr(5)], before={5: [_fresh()]})
    patch_dispatch(monkeypatch, "RealGhClient", lambda: gh)
    job = _job(
        tmp_path,
        notify_policy=notify_policy,
        retry_attempts=2,
        retry_on=("no_report",),
    )
    history = tmp_path / "state" / "history.jsonl"
    client = RecordingClient()
    config = RoutinesConfig(jobs=(job,))
    t0 = datetime.now(UTC).replace(microsecond=0)
    run_tick(config, history, client=client, now=t0)  # type: ignore[arg-type]
    outcome = run_tick(config, history, client=client, now=t0 + timedelta(minutes=1))  # type: ignore[arg-type]

    assert outcome.summaries == ("a: skipped (no_target)",)
    assert outcome.any_job_failed is False
    assert client.spawned == []
    assert client.prompts == []
    terminal = read_job(history, "a")[-1]
    assert terminal.state == "skipped"
    assert terminal.run_id is not None
    assert terminal.extra is not None
    assert terminal.extra["reason"] == "no_target"
    assert [n[0] for n in client.notifications] == (
        ["herdr-routines: a skipped"] if notified else []
    )

    # The skipped record is the occurrence having run: never missed, never retried.
    later = run_tick(config, history, client=client, now=t0 + timedelta(minutes=1))  # type: ignore[arg-type]
    assert later.summaries == ("a: not due",)
    assert client.spawned == []
    assert not [r for r in read_job(history, "a") if r.state == "missed"]


@pytest.mark.parametrize(
    "report",
    ["# ok\n", "# ok\n\nTarget: acme/widgets#99\n"],
    ids=["no-line", "other-pr"],
)
def test_selector_target_reaches_prompt_history_and_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, report: str
) -> None:
    """Code picked #7 (the draft #3 is skipped). The report neither needs to name it nor
    can redirect the gate to another PR."""
    gh = FakeSelectorGh([_pr(7), _pr(3, draft=True)], after={7: [_fresh()], 99: []})
    patch_dispatch(monkeypatch, "RealGhClient", lambda: gh)
    history = tmp_path / "state" / "history.jsonl"
    client = RecordingClient(report=report)

    outcome = _tick_twice(_job(tmp_path), client, history)

    assert outcome.summaries == ("a: done",)
    assert len(client.prompts) == 1
    assert "acme/widgets#7" in client.prompts[0]
    assert "$ROUTINE_TARGET" not in client.prompts[0]
    records = read_job(history, "a")
    running, terminal = records[-2], records[-1]
    assert running.state == "running"
    assert running.extra is not None
    assert running.extra["target"] == "acme/widgets#7"
    assert terminal.state == "done"
    assert terminal.extra is not None
    assert terminal.extra["target"] == "acme/widgets#7"
    assert {call[2] for call in gh.comment_calls} == {7}
    assert gh.list_calls == [("acme", "widgets")]


def test_oldest_unreviewed_pr_selection_rules(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prs = [
        _raw_pr(12),  # unsorted on purpose: the lowest remaining number wins
        _raw_pr(11, draft=True),
        _raw_pr(10, login="dependabot[bot]", is_bot=True),
        _raw_pr(9, login="app/dependabot", is_bot=True),
        _raw_pr(8, login="app/renovate"),  # a GitHub App by its login alone
        _raw_pr(7, login="deploy-helper", is_bot=True),  # a bot by gh's flag alone
        _raw_pr(6, login="github-actions"),
        _raw_pr(5, login="copilot-swe-agent"),
        _raw_pr(4),  # already carries a trusted code review
        _raw_pr(3),  # an untrusted marker and Copilot's quota notice: not a review
    ]
    listed = list(prs)
    gh = FakeSelectorGh(
        [],
        before={
            4: [_fresh("me")],
            3: [
                _fresh("stranger"),
                _fresh("copilot-pull-request-reviewer", COPILOT_QUOTA_NOTICE),
            ],
        },
    )
    _list_as_gh_does(monkeypatch, gh, listed)
    job = replace(
        make_tick_job(tmp_path),
        repository=REPO_URL,
        pick="oldest_unreviewed_pr",
        pick_skip_labels=("release",),
    )
    ctx = SelectorContext(job=job, gh=gh, trusted_review_authors=())

    picked = select_target(ctx)
    assert picked is not None
    assert not isinstance(picked, SelectorFailed)
    assert picked.ref == "acme/widgets#3"

    listed[:] = [p for p in prs if p["number"] != 3]
    again = select_target(ctx)
    assert again is not None
    assert not isinstance(again, SelectorFailed)
    assert again.ref == "acme/widgets#12"

    listed.clear()
    assert select_target(ctx) is None


def test_selector_and_gate_share_reviewed_predicate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gh = FakeSelectorGh([_pr(5)], before={5: [_fresh()]}, after={5: [_fresh()]})
    job = replace(
        make_tick_job(tmp_path), repository=REPO_URL, pick="oldest_unreviewed_pr"
    )
    selector_ctx = SelectorContext(job=job, gh=gh, trusted_review_authors=())
    report = tmp_path / "report.md"
    report.write_text("# ok\n")
    target = verify.VerifyTarget("acme", "widgets", 5)

    def gate() -> bool:
        return verify.review_posted(
            VerifyContext(
                job=job,
                run_id="a-1",
                started_at=datetime.now(UTC),
                report_path=report,
                gh=gh,
                trusted_review_authors=(),
                target=target,
            )
        ).passed

    # The real predicate: the PR counts as reviewed, so the selector has nothing and the
    # gate passes.
    assert select_target(selector_ctx) is None
    assert gate() is True

    # Change it once: both flip.
    monkeypatch.setattr(verify, "is_trusted_review", lambda *a, **k: False)
    assert select_target(selector_ctx) == target
    assert gate() is False


def _json_garbage_gh(monkeypatch: pytest.MonkeyPatch) -> RealGhClient:
    """The real client whose `gh pr list` exits 0 with output that is not JSON."""

    def fake_run(self: RealGhClient, argv: list[str]) -> tuple[int, str, str]:
        return (0, "me\n", "") if "user" in argv else (0, "<html>oops", "")

    monkeypatch.setattr(RealGhClient, "_run", fake_run)
    return RealGhClient()


@pytest.mark.parametrize(
    "failure",
    [
        "pr_list",
        "api_user",
        "bodies_unreadable",
        "listing_at_limit",
        "undecodable_json",
    ],
)
def test_selector_error_fails_run_before_dispatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    gh: Any
    if failure == "bodies_unreadable":
        gh = FakeSelectorGh([_pr(5)], before={5: None})
    elif failure == "listing_at_limit":
        gh = FakeSelectorGh([_pr(n) for n in range(1, 101)])
    elif failure == "undecodable_json":
        gh = _json_garbage_gh(monkeypatch)
    else:
        method = {"pr_list": "open_prs"}.get(failure, failure)
        gh = FakeSelectorGh([_pr(5)], fail=method)
    patch_dispatch(monkeypatch, "RealGhClient", lambda: gh)
    history = tmp_path / "state" / "history.jsonl"
    client = RecordingClient()

    outcome = _tick_twice(_job(tmp_path), client, history)

    assert outcome.summaries == ("a: failed (selector_failed)",)
    assert outcome.any_job_failed is True
    assert client.spawned == []
    terminal = read_job(history, "a")[-1]
    assert terminal.state == "failed"
    assert terminal.extra is not None
    assert terminal.extra["reason"] == "selector_failed"
    assert [n[0] for n in client.notifications] == ["herdr-routines: a failed"]


def _manual_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    checkout = _git_checkout(tmp_path / "checkout")
    config_path = tmp_path / "jobs.yaml"
    config_path.write_text(
        f"version: 1\njobs:\n  - name: a\n    cron: '0 3 * * *'\n    repo: {checkout}\n"
        f"    prompt: {PROMPT!r}\n    pick: oldest_unreviewed_pr\n"
        "    verify: [review_posted]\n"
    )
    monkeypatch.setattr(cli, "default_config_path", lambda: config_path)
    monkeypatch.setattr(cli, "default_lock_path", lambda: tmp_path / "tick.lock")


class _PromptScriptedClient(ScriptedClient):
    prompts: list[str]

    def agent_prompt_wait(self, *, target, text, timeout_ms):
        self.prompts = [*getattr(self, "prompts", []), text]
        status = super().agent_prompt_wait(
            target=target, text=text, timeout_ms=timeout_ms
        )
        if self.write_report_at is not None:
            _write_review_file(self.write_report_at)
        return status


def test_manual_run_uses_selector(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _manual_config(tmp_path, monkeypatch)
    reports = tmp_path / "state" / "reports"
    scripted = _PromptScriptedClient(
        write_report_at=reports / "a-manual.md", report_content="# ok\n"
    )
    monkeypatch.setattr(cli, "HerdrClient", lambda: scripted)
    argv = ["run", "a", "--run-id", "a-manual"]

    # No target: skipped, exit 0, nothing spawned.
    patch_dispatch(
        monkeypatch,
        "RealGhClient",
        lambda: FakeSelectorGh([_pr(5)], before={5: [_fresh()]}),
    )
    assert cli.main(argv) == 0
    assert scripted.calls == []

    # A selector error: failed, exit 1, nothing spawned.
    patch_dispatch(
        monkeypatch,
        "RealGhClient",
        lambda: FakeSelectorGh([_pr(5)], fail="open_prs"),
    )
    assert cli.main(argv) == 1
    assert scripted.calls == []

    # A target: it reaches the prompt and the gate, with no Target: line in the report.
    gh = FakeSelectorGh([_pr(5)], after={5: [_fresh()]})
    patch_dispatch(monkeypatch, "RealGhClient", lambda: gh)
    assert cli.main(argv) == 0
    assert "acme/widgets#5" in scripted.prompts[0]
    assert {call[2] for call in gh.comment_calls} == {5}


def _write_jobs_d(tmp_path: Path, files: dict[str, str]) -> Path:
    jobs_dir = tmp_path / "jobs.d"
    jobs_dir.mkdir(parents=True)
    for name, content in files.items():
        (jobs_dir / name).write_text(content)
    return jobs_dir


def test_selector_config_validation(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    routine = (
        f"name: a\ncron: '0 3 * * *'\nrepo: {repo}\nprompt: write $ROUTINE_REPORT\n"
    )

    # Unknown / non-string names.
    for i, bad in enumerate(("nope", "[oldest_unreviewed_pr]", "7")):
        root = tmp_path / f"bad{i}"
        root.mkdir()
        jobs_dir = _write_jobs_d(root, {"a.yaml": routine + f"pick: {bad}\n"})
        # The directory loader reports a bad job file in `errors` instead of raising.
        cfg = load_config_dir(jobs_dir)
        assert cfg.jobs == ()
        assert any("'pick'" in err for err in cfg.errors), bad

    # Explicit on a non-routine kind is an error.
    root = tmp_path / "explicit"
    root.mkdir()
    jobs_dir = _write_jobs_d(
        root,
        {
            "g.yaml": f"name: g\ncron: '0 3 * * *'\nrepo: {repo}\nkind: gated\n"
            "checks:\n  - command: 'true'\npick: oldest_unreviewed_pr\n"
        },
    )
    cfg = load_config_dir(jobs_dir)
    assert cfg.jobs == ()
    assert any("only supported on kind: routine" in err for err in cfg.errors)

    # `kind: review` fixes its selector, so an explicit `pick` is refused too.
    root = tmp_path / "explicit-review"
    root.mkdir()
    jobs_dir = _write_jobs_d(
        root,
        {
            "r.yaml": "name: r\ncron: '0 3 * * *'\nkind: review\nselect: [author]\n"
            "pick: oldest_unreviewed_pr\n"
        },
    )
    cfg = load_config_dir(jobs_dir)
    assert cfg.jobs == ()
    assert any("fixed by kind: review" in err for err in cfg.errors)

    # Inherited: a routine honors it, another kind keeps it aside and `validate` says so.
    root = tmp_path / "inherited"
    root.mkdir()
    jobs_dir = _write_jobs_d(
        root,
        {
            "defaults.yaml": "pick: oldest_unreviewed_pr\n",
            "g.yaml": f"name: g\ncron: '0 3 * * *'\nrepo: {repo}\nkind: gated\n"
            "checks:\n  - command: 'true'\n",
            "r.yaml": "name: r\ncron: '0 3 * * *'\nkind: review\nselect: [author]\n",
            "a.yaml": routine,
            "nopick.yaml": routine.replace("name: a", "name: nopick") + "pick: null\n",
        },
    )
    config = load_config(jobs_dir)
    by_name = {j.name: j for j in config.jobs}
    assert by_name["a"].pick == "oldest_unreviewed_pr"
    assert by_name["nopick"].pick is None
    assert by_name["g"].pick is None
    assert by_name["g"].ignored_keys == (
        IgnoredKey("pick", "kind_drops_inherited", "gated"),
    )
    # `kind: review` fixes its own selector: the default is overridden, not ignored.
    assert by_name["r"].pick == "my_open_prs"
    assert by_name["r"].ignored_keys == ()
    findings = check_config(config, systemd_unit=tmp_path / "x.service")
    err = "\n".join(f.message for f in findings if f.severity == "warning")
    assert "g: inherits pick from defaults but kind gated does not honor it" in err
    assert "a: inherits pick" not in err
    assert "r: inherits pick" not in err


def test_selector_registry_matches_the_config_names() -> None:
    assert set(TARGET_SELECTORS) | set(MULTI_TARGET_REGISTRY) == VALID_TARGET_SELECTORS
    assert set(MULTI_TARGET_REGISTRY) == MULTI_TARGET_SELECTORS
    assert not set(TARGET_SELECTORS) & set(MULTI_TARGET_REGISTRY)


# -- pick_skip_labels (issue 101): oldest_unreviewed_pr skips labeled PRs ---------------


def test_oldest_unreviewed_pr_skips_labeled_prs_and_picks_the_next(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two configured labels, and the two oldest PRs carry one each (in both payload
    shapes): any configured label drops a PR, and the next eligible one is returned."""
    gh = FakeSelectorGh([])
    _list_as_gh_does(
        monkeypatch,
        gh,
        [
            _raw_pr(1, labels=[{"name": "release"}]),
            _raw_pr(2, labels={"nodes": [{"name": "needs-review"}]}),
            _raw_pr(3),
        ],
    )
    job = _pick_job(tmp_path, pick_skip_labels=("release", "needs-review"))

    picked = _select(job, gh)

    assert picked is not None
    assert not isinstance(picked, SelectorFailed)
    assert picked.ref == "acme/widgets#3"


def test_oldest_unreviewed_pr_returns_no_target_when_only_labeled_prs_are_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gh = FakeSelectorGh([_pr(3, labels=("release",)), _pr(4, labels=("Release",))])
    patch_dispatch(monkeypatch, "RealGhClient", lambda: gh)
    history = tmp_path / "state" / "history.jsonl"
    client = RecordingClient()

    outcome = _tick_twice(
        _job(tmp_path, pick_skip_labels=("release",)), client, history
    )

    assert outcome.summaries == ("a: skipped (no_target)",)
    assert outcome.any_job_failed is False
    assert client.spawned == []
    assert client.prompts == []
    terminal = read_job(history, "a")[-1]
    assert terminal.state == "skipped"
    assert terminal.extra is not None
    assert terminal.extra["reason"] == "no_target"


@pytest.mark.parametrize("skip_labels", [None, ()], ids=["absent", "empty"])
def test_oldest_unreviewed_pr_without_skip_labels_is_unchanged(
    tmp_path: Path, skip_labels: tuple[str, ...] | None
) -> None:
    """No configured labels means the filter does not run at all: the labeled PR is
    still the oldest eligible one."""
    gh = FakeSelectorGh([_pr(3, labels=("release",)), _pr(4)])

    # An absent key is the default `()`; an explicit `[]` resolves to it too.
    job = (
        _pick_job(tmp_path)
        if skip_labels is None
        else _pick_job(tmp_path, pick_skip_labels=skip_labels)
    )
    assert job.pick_skip_labels == ()

    picked = _select(job, gh)

    assert picked is not None
    assert not isinstance(picked, SelectorFailed)
    assert picked.ref == "acme/widgets#3"


@pytest.mark.parametrize(
    ("configured", "label", "skipped"),
    [
        (("release",), "Release", True),
        (("Release",), "release", True),
        (("release",), "pre-release", False),
    ],
    ids=["configured-lower", "configured-upper", "whole-name-only"],
)
def test_pick_skip_labels_matching_is_case_insensitive(
    tmp_path: Path,
    configured: tuple[str, ...],
    label: str,
    skipped: bool,
) -> None:
    gh = FakeSelectorGh([_pr(3, labels=(label,)), _pr(4)])
    job = _pick_job(tmp_path, pick_skip_labels=configured)

    picked = _select(job, gh)

    assert picked is not None
    assert not isinstance(picked, SelectorFailed)
    assert picked.ref == ("acme/widgets#4" if skipped else "acme/widgets#3")


@pytest.mark.parametrize(
    "payload",
    ["missing", "null", "string", "bad-nodes", "bad-entry", "bad-name"],
)
def test_oldest_unreviewed_pr_fails_closed_on_unreadable_labels(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, payload: str
) -> None:
    """With a skip list set, "cannot tell" is a selector failure, never "not skipped"."""
    unreadable = _raw_pr(5)
    if payload == "missing":
        del unreadable["labels"]
    elif payload == "null":
        unreadable["labels"] = None
    elif payload == "string":
        unreadable["labels"] = "release"
    elif payload == "bad-nodes":
        unreadable["labels"] = {"nodes": {"name": "release"}}
    elif payload == "bad-entry":
        unreadable["labels"] = [7]
    else:
        unreadable["labels"] = [{"name": 7}]
    job = _pick_job(tmp_path, pick_skip_labels=("release",))

    listed = [unreadable]
    gh = FakeSelectorGh([])
    _list_as_gh_does(monkeypatch, gh, listed)

    failed = _select(job, gh)

    assert isinstance(failed, SelectorFailed)
    assert failed.reason == "selector_failed"
    assert "acme/widgets#5" in failed.error

    # The cheap exclusions run first: a draft and a bot never need a readable payload.
    draft = _raw_pr(1, draft=True)
    del draft["labels"]
    bot = _raw_pr(2, login="dependabot[bot]", is_bot=True)
    del bot["labels"]
    listed[:] = [draft, bot, _raw_pr(3)]
    picked = _select(job, gh)
    assert picked is not None
    assert not isinstance(picked, SelectorFailed)
    assert picked.ref == "acme/widgets#3"


def test_pick_skip_labels_config_validation(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    job = (
        "jobs:\n"
        "  - name: a\n"
        "    cron: '0 3 * * *'\n"
        f"    repo: {repo}\n"
        "    prompt: write $ROUTINE_REPORT\n"
    )

    def load(text: str) -> RoutinesConfig:
        path = tmp_path / "jobs.yaml"
        path.write_text("version: 1\n" + text)
        return load_config(path)

    def rejected(text: str) -> None:
        with pytest.raises(ConfigError) as excinfo:
            load(text)
        message = str(excinfo.value)
        assert "pick_skip_labels" in message
        assert "oldest_unreviewed_pr" in message

    # Accepted: an explicit pick, and one inherited from defaults.yaml.
    explicit = load(
        job + "    pick: oldest_unreviewed_pr\n"
        "    pick_skip_labels: [release, needs-review]\n"
    )
    assert explicit.jobs[0].pick == "oldest_unreviewed_pr"
    assert explicit.jobs[0].pick_skip_labels == ("release", "needs-review")

    inherited = load(
        "defaults:\n  pick: oldest_unreviewed_pr\n"
        + job
        + "    pick_skip_labels: [release]\n"
    )
    assert inherited.jobs[0].pick == "oldest_unreviewed_pr"
    assert inherited.jobs[0].pick_skip_labels == ("release",)

    # Rejected for every other resolved pick.
    rejected(job + "    pick: null\n    pick_skip_labels: [release]\n")
    rejected(
        job + "    pick: my_open_prs\n    select: [author]\n"
        "    pick_skip_labels: [release]\n"
    )
    # kind: review fixes its pick to my_open_prs.
    rejected(
        "jobs:\n"
        "  - name: r\n"
        "    cron: '0 3 * * *'\n"
        "    kind: review\n"
        "    select: [author]\n"
        "    pick_skip_labels: [release]\n"
    )
    # A kind: gated job's inherited pick is ignored, so no selector runs.
    rejected(
        "defaults:\n  pick: oldest_unreviewed_pr\n"
        "jobs:\n"
        "  - name: g\n"
        "    cron: '0 3 * * *'\n"
        f"    repo: {repo}\n"
        "    kind: gated\n"
        "    checks:\n"
        "      - command: 'true'\n"
        "    pick_skip_labels: [release]\n"
    )

    # Per-job only: defaults.yaml refuses it as an unknown key.
    jobs_dir = _write_jobs_d(
        tmp_path / "defaults",
        {
            "defaults.yaml": "pick_skip_labels: [release]\n",
            "a.yaml": f"name: a\ncron: '0 3 * * *'\nrepo: {repo}\nprompt: write\n",
        },
    )
    with pytest.raises(ConfigError, match="pick_skip_labels") as excinfo:
        load_config_dir(jobs_dir)
    assert "unknown" in str(excinfo.value)


@pytest.mark.parametrize(
    "value",
    ["release", "[7]", '[""]'],
    ids=["not-a-list", "non-string-entry", "empty-entry"],
)
def test_pick_skip_labels_rejects_malformed_values(tmp_path: Path, value: str) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    head = (
        "version: 1\n"
        "jobs:\n"
        "  - name: a\n"
        "    cron: '0 3 * * *'\n"
        f"    repo: {repo}\n"
        "    prompt: write $ROUTINE_REPORT\n"
        "    pick: oldest_unreviewed_pr\n"
    )

    def load(text: str) -> RoutinesConfig:
        path = tmp_path / "jobs.yaml"
        path.write_text(text)
        return load_config(path)

    # A well-formed list is accepted, so the rejection below is about the value.
    assert load(head + "    pick_skip_labels: [release]\n").jobs[
        0
    ].pick_skip_labels == ("release",)

    with pytest.raises(ConfigError, match="pick_skip_labels") as excinfo:
        load(head + f"    pick_skip_labels: {value}\n")
    # Not the generic unknown-key path: the key is recognized but its value is bad.
    assert "unknown key" not in str(excinfo.value)


def test_a_label_skipped_pr_is_not_review_probed(tmp_path: Path) -> None:
    gh = FakeSelectorGh([_pr(3, labels=("release",)), _pr(4)])
    job = _pick_job(tmp_path, pick_skip_labels=("release",))

    picked = _select(job, gh)

    assert picked is not None
    assert not isinstance(picked, SelectorFailed)
    assert picked.ref == "acme/widgets#4"
    # The skipped PR costs no review-thread call; the eligible one is still probed.
    assert [call[2] for call in gh.comment_calls] == [4]


def test_label_skip_logs_one_info_line_per_pr(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    gh = FakeSelectorGh(
        [_pr(3, labels=("Release",)), _pr(4, labels=("release",)), _pr(5)]
    )
    job = _pick_job(tmp_path, pick_skip_labels=("release",))
    ctx = SelectorContext(job=job, gh=gh, trusted_review_authors=())

    def info_lines() -> list[str]:
        return [
            record.getMessage()
            for record in caplog.records
            if record.name == "herdr_routines.target_selectors"
            and record.levelno == logging.INFO
        ]

    with caplog.at_level(logging.INFO, logger="herdr_routines.target_selectors"):
        picked = select_target(ctx)

    assert picked is not None
    assert not isinstance(picked, SelectorFailed)
    assert picked.ref == "acme/widgets#5"
    lines = info_lines()
    assert len(lines) == 2
    assert any(
        line.startswith("a:") and "#3" in line and "Release" in line for line in lines
    )
    assert any(
        line.startswith("a:") and "#4" in line and "release" in line for line in lines
    )

    # A selection that skips nothing logs no skip line.
    caplog.clear()
    gh.prs = [_pr(6)]
    with caplog.at_level(logging.INFO, logger="herdr_routines.target_selectors"):
        picked = select_target(ctx)
    assert picked is not None
    assert not isinstance(picked, SelectorFailed)
    assert picked.ref == "acme/widgets#6"
    assert info_lines() == []


def test_fitted_review_example_documents_pick_skip_labels() -> None:
    path = (
        Path(__file__).resolve().parents[1]
        / "deploy"
        / "jobs.d"
        / "fitted-pr-review.yaml"
    )
    text = path.read_text()
    raw = yaml.safe_load(text)
    assert isinstance(raw, dict)
    assert raw["enabled"] is False
    assert raw["pick"] == "oldest_unreviewed_pr"
    # Documented in the header comment, with the pick it needs.
    header = "\n".join(
        line for line in text.splitlines() if line.lstrip().startswith("#")
    )
    assert "pick_skip_labels" in header
    assert "oldest_unreviewed_pr" in header
    # The live keys are otherwise the same example config.
    assert set(raw) - {"pick_skip_labels"} == {
        "enabled",
        "cron",
        "repo",
        "workspace",
        "base",
        "agent_kind",
        "model",
        "pick",
        "prompt",
        "verify",
        "timeout_ms",
        "start_timeout_ms",
        "on_missed",
        "notify_policy",
    }
