"""What a user sees when GitHub is read (issue 110): the tick, a gate and the CLI over the
real `RealGhClient`, with only the `gh` binary replaced (`tests/gh_wire.py`).
"""

import logging
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest

from herdr_routines import cli
from herdr_routines.auto_fix import poll_github_event
from herdr_routines.config import GateCheck, GithubEventMatch
from herdr_routines.gates import run_ci_gate
from herdr_routines.github import RealGhClient
from herdr_routines.history import HistoryExtra, HistoryRecord, append, read_job
from herdr_routines.self_update import commit_ci_state
from herdr_routines.target_selectors import SelectorContext, select_target
from tests.dispatch_modules import patch_dispatch
from tests.gh_wire import GhWire, newest_issues, wire_check, wire_pr
from tests.test_github_event import (
    RecordingHerdrClient,
    _dispatched_numbers,
    _event_ticks,
    _init_repo,
    _issue_job,
    _make_event_job,
    _register_then_tick,
)
from tests.test_target_selectors import RecordingClient, _job, _tick_twice

T0 = datetime(2026, 10, 13, 5, 0, 0, tzinfo=UTC)
RED = [wire_check("tests", "FAILURE")]


def _event_prompts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    query: str,
    match: GithubEventMatch | None = None,
) -> list[str]:
    """The prompts of one tick of an event job polling `query` against the wire."""
    check = GateCheck(kind="github_event", query=query, match=match or {})
    job = _make_event_job(_init_repo(tmp_path), checks=(check,))
    client = RecordingHerdrClient()
    _register_then_tick(job, tmp_path, monkeypatch, RealGhClient(), client, at=T0)  # type: ignore[arg-type]
    return client.prompts


def _lines(prompt: str) -> list[str]:
    return [line.strip() for line in prompt.splitlines()]


def test_event_prompt_carries_the_title_github_holds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    GhWire(prs=[wire_pr(7)]).install(monkeypatch)

    (prompt,) = _event_prompts(tmp_path, monkeypatch, "prs:labels")

    assert "Title: Title of PR 7" in _lines(prompt)


@pytest.mark.parametrize("query", ["prs:labels", "ci:failed"])
def test_event_prompt_leaves_out_an_untrusted_title(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, query: str
) -> None:
    stranger = {"login": "stranger", "is_bot": False}
    pr = wire_pr(7, author=stranger, statusCheckRollup=RED)
    GhWire(prs=[pr], aggregate="FAILURE").install(monkeypatch)

    (prompt,) = _event_prompts(tmp_path, monkeypatch, query)

    assert "Title" not in prompt


@pytest.mark.parametrize("query", ["prs:labels", "ci:failed"])
def test_event_prompt_carries_the_title_of_the_author_the_check_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, query: str
) -> None:
    stranger = {"login": "stranger", "is_bot": False}
    pr = wire_pr(7, author=stranger, statusCheckRollup=RED)
    GhWire(prs=[pr], aggregate="FAILURE").install(monkeypatch)

    (prompt,) = _event_prompts(tmp_path, monkeypatch, query, {"author": "stranger"})

    assert "Title: Title of PR 7" in _lines(prompt)


def test_event_is_dispatched_without_a_title_when_the_viewer_is_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    GhWire(prs=[wire_pr(7)], viewer_fails=True).install(monkeypatch)

    (prompt,) = _event_prompts(tmp_path, monkeypatch, "prs:labels")

    assert "Title" not in prompt


def test_a_cancelled_check_is_not_a_failed_ci_event(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """GitHub's aggregate calls a cancelled check a failure; this tool does not."""
    checks = [wire_check("deploy", "CANCELLED"), wire_check("tests", "SUCCESS")]
    pr = wire_pr(7, statusCheckRollup=checks)
    GhWire(prs=[pr], aggregate="FAILURE").install(monkeypatch)

    assert _event_prompts(tmp_path, monkeypatch, "ci:failed") == []


def test_a_cut_list_of_checks_is_judged_by_the_aggregate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pr = wire_pr(7, statusCheckRollup=[wire_check("tests", "SUCCESS")])
    GhWire(prs=[pr], aggregate="FAILURE", checks_cut=True).install(monkeypatch)

    assert len(_event_prompts(tmp_path, monkeypatch, "ci:failed")) == 1


def test_the_oldest_unreviewed_pr_is_never_a_fork(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    GhWire(prs=[wire_pr(9), wire_pr(3, isCrossRepository=True)]).install(monkeypatch)
    context = SelectorContext(
        job=_job(tmp_path), gh=RealGhClient(), trusted_review_authors=()
    )

    with caplog.at_level(logging.INFO):
        target = select_target(context)

    assert getattr(target, "number", None) == 9
    assert "skipping #3" in caplog.text


def test_a_run_with_only_fork_prs_has_no_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    patch_dispatch(monkeypatch, "ensure_repo", lambda job: job.repo)
    monkeypatch.setattr("herdr_routines.runner.ensure_repo", lambda job: job.repo)
    monkeypatch.setenv("HERDR_PLUGIN_STATE_DIR", str(tmp_path / "state"))
    GhWire(prs=[wire_pr(3, isCrossRepository=True)]).install(monkeypatch)
    history = tmp_path / "state" / "history.jsonl"
    client = RecordingClient()

    _tick_twice(_job(tmp_path), client, history)

    extra = read_job(history, "a")[-1].extra
    assert extra is not None
    assert extra["reason"] == "no_target"
    assert client.spawned == []


_UNFOLLOWABLE: dict[str, object] = {
    "data": {
        "repository": {
            "pullRequest": {
                "reviewThreads": {"pageInfo": {"hasNextPage": True}, "nodes": []},
                "reviews": {"nodes": []},
            }
        }
    }
}


def _wire_thread(number: int, *, answered: bool) -> dict[str, object]:
    comments = [
        {
            "databaseId": number * 10 + i,
            "author": {"login": "testuser"},
            "body": "note",
            "url": f"u{number}",
            "createdAt": "2026-10-13T00:00:00Z",
        }
        for i in range(2 if answered else 1)
    ]
    return {
        "id": f"T_{number}",
        "isResolved": False,
        "isOutdated": False,
        "path": "a.py",
        "line": 1,
        "comments": {"totalCount": len(comments), "nodes": comments},
    }


@pytest.mark.parametrize(("answered", "code"), [(True, 0), (False, 1)])
def test_gate_7_reads_past_the_first_page_of_threads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, answered: bool, code: int
) -> None:
    threads = [_wire_thread(n, answered=True) for n in range(100)]
    threads.append(_wire_thread(100, answered=answered))
    GhWire(threads=threads).install(monkeypatch)
    repo = _init_repo(tmp_path)

    assert cli.main(["gate", "--stage", "7", "--pr", "7", "--repo", str(repo)]) == code


@pytest.mark.parametrize(
    "wire",
    [
        GhWire(graphql_reply={"data": {"repository": {}}}),
        GhWire(graphql_reply=_UNFOLLOWABLE),
    ],
    ids=["no-pull-request", "a-next-page-without-a-cursor"],
)
def test_gate_7_fails_when_it_cannot_read_every_thread(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, wire: GhWire
) -> None:
    wire.install(monkeypatch)
    repo = _init_repo(tmp_path)

    code = cli.main(["gate", "--stage", "7", "--pr", "7", "--repo", str(repo)])

    assert code == 1


def test_the_ci_gate_cannot_run_without_a_list_of_checks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A PR without checks answers `[]`; a reply without a list is no answer at all."""
    GhWire(prs=[wire_pr(7, statusCheckRollup=None)]).install(monkeypatch)
    slept: list[float] = []
    now = [0.0]

    def sleep(seconds: float) -> None:
        slept.append(seconds)
        now[0] += seconds

    with pytest.raises(RuntimeError):
        run_ci_gate(
            RealGhClient(),
            owner="test",
            repo="repo",
            pr=7,
            clock=lambda: now[0],
            sleep=sleep,
        )

    assert slept == []


def test_an_issue_opened_after_the_baseline_fires_an_event(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wire = GhWire().install(monkeypatch)
    job = _issue_job(_init_repo(tmp_path))
    client = RecordingHerdrClient()
    tick = _event_ticks(job, tmp_path, monkeypatch, RealGhClient(), client)  # type: ignore[arg-type]
    tick(1)

    wire.issues = [
        {
            "number": 7,
            "title": "Issue 7",
            "author": {"__typename": "User", "login": "testuser"},
            "labels": {"nodes": []},
        }
    ]
    tick(2)

    assert _dispatched_numbers(client) == [7]


def test_a_poll_github_cannot_answer_fails_and_keeps_what_was_seen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    issue = {
        "id": "I_7",
        "number": 7,
        "title": "Issue 7",
        "author": {"__typename": "User", "login": "testuser"},
        "labels": {"nodes": []},
    }
    wire = GhWire(issues=[issue]).install(monkeypatch)
    job = _issue_job(_init_repo(tmp_path))
    client = RecordingHerdrClient()
    tick = _event_ticks(job, tmp_path, monkeypatch, RealGhClient(), client)  # type: ignore[arg-type]
    tick(1)  # the open issue is the baseline

    wire.graphql_reply = {"data": {}}
    assert "github_event_poll_failed" in tick(2)

    wire.graphql_reply = None
    tick(3)
    assert _dispatched_numbers(client) == []


def test_a_commit_with_more_check_runs_than_one_page_is_not_green(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every run on the first page passed; the failed one is past it."""
    runs = [wire_check(f"job-{n}", "success", status="completed") for n in range(130)]
    runs[-1] = wire_check("job-129", "failure", status="completed")
    GhWire(check_runs=runs).install(monkeypatch)

    verdict = commit_ci_state(RealGhClient(), owner="test", repo="repo", sha="a" * 40)

    assert verdict.passed is False


def test_a_full_list_of_open_prs_is_warned_about_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    prs = [wire_pr(n, labels=[]) for n in range(1, 131)]
    GhWire(prs=prs).install(monkeypatch)
    check = replace(
        GateCheck(kind="github_event", query="prs:labels"), match={"label": "ready"}
    )

    with caplog.at_level(logging.WARNING):
        poll_github_event(RealGhClient(), owner="test", repo="repo", check=check)

    warnings = [r.message for r in caplog.records if r.levelname == "WARNING"]
    assert len(warnings) == 1
    assert "100" in warnings[0]
    assert "open PRs" in warnings[0]


def test_an_old_issue_that_slides_into_the_window_is_not_news(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The read returns the newest 50 open issues, so closing one of them brings an
    older one, never seen, into the answer."""
    window = range(11, 61)
    wire = GhWire(issues=newest_issues(*window)).install(monkeypatch)
    job = _issue_job(_init_repo(tmp_path))
    client = RecordingHerdrClient()
    tick = _event_ticks(job, tmp_path, monkeypatch, RealGhClient(), client)  # type: ignore[arg-type]
    tick(1)

    still_open = [n for n in window if n != 40]
    wire.issues = newest_issues(10, *still_open)
    tick(2)

    assert _dispatched_numbers(client) == []

    wire.issues = newest_issues(61, *still_open)
    tick(3)

    assert _dispatched_numbers(client) == [61]


def test_a_new_issue_left_over_the_cap_is_not_taken_for_backlog(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only the newer of two new issues fits the first tick. The older one is older than
    everything seen, yet it was opened after the baseline."""
    wire = GhWire().install(monkeypatch)
    job = replace(_issue_job(_init_repo(tmp_path)), max_workers_per_tick=1)
    client = RecordingHerdrClient()
    tick = _event_ticks(job, tmp_path, monkeypatch, RealGhClient(), client)  # type: ignore[arg-type]
    tick(1)

    wire.issues = newest_issues(10, 11)
    tick(2)
    tick(3)

    assert _dispatched_numbers(client) == [11, 10]


def test_a_bot_the_check_names_keeps_its_title(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The poll names the bot `dependabot`, `gh pr view` names it `app/dependabot`."""
    bot = {"login": "app/dependabot", "is_bot": True}
    pr = wire_pr(7, author=bot, statusCheckRollup=RED)
    GhWire(prs=[pr], aggregate="FAILURE").install(monkeypatch)

    (prompt,) = _event_prompts(
        tmp_path, monkeypatch, "ci:failed", {"author": "dependabot"}
    )

    assert "Title: Title of PR 7" in _lines(prompt)


def test_the_backlog_rule_outlives_a_pruned_baseline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`prune history` deletes old rolls, and the baseline is written only once."""
    wire = GhWire(issues=newest_issues(*range(11, 61))).install(monkeypatch)
    job = _issue_job(_init_repo(tmp_path))
    client = RecordingHerdrClient()
    tick = _event_ticks(job, tmp_path, monkeypatch, RealGhClient(), client)  # type: ignore[arg-type]
    tick(1)
    wire.issues = newest_issues(*range(12, 62))
    tick(2)
    history = tmp_path / "state" / "history.jsonl"
    rows = history.read_text().splitlines(keepends=True)
    history.write_text("".join(r for r in rows if '"baseline"' not in r))

    # Closing #40 brings #11 back into the answer.
    wire.issues = newest_issues(*(n for n in range(11, 62) if n != 40))
    tick(3)

    assert _dispatched_numbers(client) == [61]


def test_a_job_switched_to_issues_opened_takes_a_baseline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wire = GhWire(prs=[wire_pr(7)], issues=newest_issues(3, 4)).install(monkeypatch)
    repo = _init_repo(tmp_path)
    client = RecordingHerdrClient()
    before = _make_event_job(repo)
    _register_then_tick(before, tmp_path, monkeypatch, RealGhClient(), client, at=T0)  # type: ignore[arg-type]
    switched = replace(_issue_job(repo), name=before.name)

    tick = _event_ticks(switched, tmp_path, monkeypatch, RealGhClient(), client)  # type: ignore[arg-type]
    tick(1)

    assert _dispatched_numbers(client) == [7]
    wire.issues = newest_issues(3, 4, 5)
    tick(2)

    assert _dispatched_numbers(client) == [7, 5]


def test_ids_of_another_query_do_not_break_the_issues_poll(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A row that names no query counts, whatever ids it holds."""
    GhWire(issues=newest_issues(3)).install(monkeypatch)
    job = _issue_job(_init_repo(tmp_path))
    old = HistoryExtra(last_seen_event_ids=["evt-pr-7-go", "evt-ci-900"])
    history = tmp_path / "state" / "history.jsonl"
    append(history, HistoryRecord.new(ts=T0, job=job.name, state="done", extra=old))
    client = RecordingHerdrClient()

    tick = _event_ticks(job, tmp_path, monkeypatch, RealGhClient(), client)  # type: ignore[arg-type]
    tick(1)

    assert _dispatched_numbers(client) == [3]
