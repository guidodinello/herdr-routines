"""`RealGhClient` over recorded `gh` replies (synthetic names and text): what each read
returns, and that a reply with no answer in it raises instead of reading as empty."""

import ast
import json
import subprocess
from collections.abc import Callable
from datetime import UTC, datetime
from functools import partial
from pathlib import Path

import pytest

import herdr_routines
from herdr_routines.github import (
    AuthoredText,
    Check,
    Comment,
    GitHubError,
    MergedPr,
    OwnPR,
    PullRequest,
    RealGhClient,
    RepositoryInfo,
    ReviewThread,
    TrustedAuthors,
    has_open_pr,
    merged_prs,
    open_pr_paths,
    own_open_prs,
)
from tests.gh_wire import GhWire, newest_issues, read_wire, wire_pr

TRUSTED = TrustedAuthors.of(["Reviewer"], viewer_login="me")
T1 = datetime(2026, 10, 24, 1, 0, 0, tzinfo=UTC)
T2 = datetime(2026, 10, 24, 2, 0, 0, tzinfo=UTC)
ACTIONS_URL = "https://github.com/o/r/actions/runs/12/job/3"


class Recorded:
    """Answers every `gh` call with the next recorded reply, keeping the argv."""

    def __init__(
        self, monkeypatch: pytest.MonkeyPatch, *replies: object, code: int = 0
    ) -> None:
        self.argvs: list[list[str]] = []
        self._replies = list(replies)
        self._code = code
        monkeypatch.setattr(RealGhClient, "_run", self._run)

    def _run(
        self, argv: list[str], *, stdin: str | None = None
    ) -> tuple[int, str, str]:
        self.argvs.append(argv)
        reply = self._replies.pop(0) if len(self._replies) > 1 else self._replies[0]
        out = reply if isinstance(reply, str) else json.dumps(reply)
        return self._code, out, "gh: something went wrong" if self._code else ""

    def fields(self) -> list[str]:
        argv = self.argvs[0]
        return argv[argv.index("--json") + 1].split(",")

    def query(self) -> str:
        return next(a for a in self.argvs[0] if a.startswith("query="))


def _pr_node(**overrides: object) -> dict[str, object]:
    node: dict[str, object] = {
        "number": 7,
        "url": "https://github.com/o/r/pull/7",
        "title": "Add the exporter",
        "headRefName": "auto/exporter",
        "headRefOid": "a" * 40,
        "author": {"login": "me", "is_bot": False},
        "isDraft": False,
        "isCrossRepository": False,
        "labels": [{"name": "ready"}],
    }
    return node | overrides


def _graphql(**data: object) -> dict[str, object]:
    return {"data": data}


# -- who is trusted, and what a text says about itself --------------------------


def test_trusted_authors_ignore_case_and_never_trust_a_deleted_account() -> None:
    trusted = TrustedAuthors.of(["  Reviewer  ", ""], viewer_login="Me")

    assert [trusted.trusts(n) for n in ("reviewer", "ME", "you", "", None)] == [
        True,
        True,
        False,
        False,
        False,
    ]


def test_authored_text_reaches_only_a_trusted_author_and_is_not_printed() -> None:
    mine = AuthoredText("me", "secret words")

    assert mine.text_from(TRUSTED) == "secret words"
    assert AuthoredText("stranger", "hi").text_from(TRUSTED) is None
    assert AuthoredText("me", "").text_from(TRUSTED) == ""
    assert "secret words" not in repr(mine)


# -- viewer and listings --------------------------------------------------------


@pytest.mark.parametrize(("reply", "code"), [("", 0), ("me\n", 1)])
def test_an_unknown_viewer_raises(
    monkeypatch: pytest.MonkeyPatch, reply: str, code: int
) -> None:
    Recorded(monkeypatch, reply, code=code)

    with pytest.raises(GitHubError, match="gh auth"):
        RealGhClient().api_user()


def test_open_prs_reads_every_field(monkeypatch: pytest.MonkeyPatch) -> None:
    gh = Recorded(monkeypatch, [_pr_node(), "junk", {"number": "x"}])

    (pr,) = RealGhClient().open_prs(owner="o", repo="r")

    assert pr == PullRequest(
        number=7,
        url="https://github.com/o/r/pull/7",
        title=AuthoredText("me", "Add the exporter"),
        head_ref="auto/exporter",
        head_sha="a" * 40,
        author="me",
        author_is_bot=False,
        is_draft=False,
        in_this_repo=True,
        labels=("ready",),
    )
    assert set(gh.fields()) == {
        "number",
        "url",
        "title",
        "headRefName",
        "headRefOid",
        "author",
        "isDraft",
        "isCrossRepository",
        "labels",
    }


@pytest.mark.parametrize("answer", [True, None, "false"])
def test_only_an_explicit_answer_puts_a_pr_in_this_repository(
    monkeypatch: pytest.MonkeyPatch, answer: object
) -> None:
    Recorded(monkeypatch, [_pr_node(isCrossRepository=answer)])

    (pr,) = RealGhClient().open_prs(owner="o", repo="r")

    assert pr.in_this_repo is False


@pytest.mark.parametrize(
    ("author", "bot"),
    [
        ({"login": "x", "is_bot": True}, True),
        ({"login": "dependabot", "__typename": "Bot"}, True),
        ({"login": "app/anything"}, True),
        ({"login": "renovate[bot]"}, True),
        ({"login": "copilot-reviewer"}, True),
        ({"login": "me"}, False),
        (None, False),
    ],
)
def test_a_bot_author_is_marked(
    monkeypatch: pytest.MonkeyPatch, author: object, bot: bool
) -> None:
    Recorded(monkeypatch, [_pr_node(author=author)])

    (pr,) = RealGhClient().open_prs(owner="o", repo="r")

    assert pr.author_is_bot is bot


@pytest.mark.parametrize("labels", [None, "ready", [{"nam": "x"}], ["ready"]])
def test_labels_that_cannot_be_read_are_not_no_labels(
    monkeypatch: pytest.MonkeyPatch, labels: object
) -> None:
    Recorded(monkeypatch, [_pr_node(labels=labels)])

    (pr,) = RealGhClient().open_prs(owner="o", repo="r")

    assert pr.labels is None


@pytest.mark.parametrize(("reply", "code"), [("<html>", 0), ({}, 0), ([], 1)])
def test_a_list_github_did_not_give_is_not_an_empty_one(
    monkeypatch: pytest.MonkeyPatch, reply: object, code: int
) -> None:
    Recorded(monkeypatch, reply, code=code)

    with pytest.raises(GitHubError):
        RealGhClient().open_prs(owner="o", repo="r")


def test_a_missing_gh_is_a_github_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def missing(*args: object, **kwargs: object) -> None:
        raise FileNotFoundError("gh")

    monkeypatch.setattr(subprocess, "run", missing)

    with pytest.raises(GitHubError, match="could not run gh"):
        RealGhClient().open_prs(owner="o", repo="r")


def _listed(number: int, aggregate: str, *checks: object, cut: bool = False) -> object:
    contexts = {"pageInfo": {"hasNextPage": cut}, "nodes": list(checks)}
    return _pr_node(
        number=number,
        author={"__typename": "User", "login": "me"},
        labels={"nodes": []},
        statusCheckRollup={"state": aggregate, "contexts": contexts},
    )


def test_failed_ci_is_judged_check_by_check(monkeypatch: pytest.MonkeyPatch) -> None:
    ran = {"name": "tests", "status": "COMPLETED"}
    nodes = [
        _listed(1, "FAILURE", ran | {"conclusion": "FAILURE"}),
        _listed(2, "FAILURE", ran | {"conclusion": "CANCELLED"}),
        _listed(3, "FAILURE", {"context": "deploy", "state": "ERROR"}),
        _listed(4, "FAILURE", ran | {"conclusion": "SUCCESS"}, cut=True),
        _listed(5, "SUCCESS", ran | {"conclusion": "SUCCESS"}, cut=True),
        _pr_node(number=6, statusCheckRollup=None),
    ]
    gh = Recorded(monkeypatch, _graphql(repository={"pullRequests": {"nodes": nodes}}))

    failed = RealGhClient().prs_with_failed_ci(owner="o", repo="r")

    assert [pr.number for pr in failed] == [1, 3, 4]
    assert "contexts(first: 100)" in gh.query()
    assert "isCrossRepository" in gh.query()


@pytest.mark.parametrize(
    "reply",
    [
        {},
        _graphql(repository={}),
        _graphql(
            repository={"pullRequests": {"nodes": [_pr_node(statusCheckRollup={})]}}
        ),
        {"errors": [{"message": "boom"}], "data": {}},
        "not json",
    ],
)
def test_a_shapeless_failed_ci_reply_raises(
    monkeypatch: pytest.MonkeyPatch, reply: object
) -> None:
    Recorded(monkeypatch, reply)

    with pytest.raises(GitHubError):
        RealGhClient().prs_with_failed_ci(owner="o", repo="r")


def test_open_issues(monkeypatch: pytest.MonkeyPatch) -> None:
    node = {
        "number": 4,
        "title": "It breaks",
        "author": {"login": "me"},
        "labels": {"nodes": [{"name": "bug"}]},
    }
    Recorded(monkeypatch, _issue_page([node], cursor=None))

    (issue,) = RealGhClient().open_issues(owner="o", repo="r")

    assert (issue.number, issue.author, issue.labels) == (4, "me", ("bug",))
    assert issue.title.text_from(TRUSTED) == "It breaks"


def _issue_page(nodes: list[object], *, cursor: str | None) -> object:
    page = {"hasNextPage": cursor is not None, "endCursor": cursor}
    return _graphql(repository={"issues": {"pageInfo": page, "nodes": nodes}})


def test_open_issues_reads_every_page() -> None:
    wire = GhWire(issues=newest_issues(*range(1, 251)))

    issues = read_wire(wire, lambda gh: gh.open_issues(owner="o", repo="r"))

    assert [issue.number for issue in issues] == list(range(250, 0, -1))
    assert len(wire.argvs) == 3


@pytest.mark.parametrize("node", [{}, "junk"])
def test_an_unreadable_issue_is_not_left_out(
    monkeypatch: pytest.MonkeyPatch, node: object
) -> None:
    Recorded(monkeypatch, _issue_page([{"number": 1}, node], cursor=None))

    with pytest.raises(GitHubError):
        RealGhClient().open_issues(owner="o", repo="r")


@pytest.mark.parametrize("cursor", ["", "c1"], ids=["no-cursor", "cursor-not-moving"])
def test_open_issues_never_returns_part_of_the_list(
    monkeypatch: pytest.MonkeyPatch, cursor: str
) -> None:
    Recorded(monkeypatch, _issue_page([{"number": 1}], cursor=cursor))

    with pytest.raises(GitHubError, match="next page"):
        RealGhClient().open_issues(owner="o", repo="r")


@pytest.mark.parametrize("reply", [{}, _graphql(), _graphql(repository={"issues": {}})])
def test_a_shapeless_issue_list_raises(
    monkeypatch: pytest.MonkeyPatch, reply: object
) -> None:
    Recorded(monkeypatch, reply)

    with pytest.raises(GitHubError):
        RealGhClient().open_issues(owner="o", repo="r")


# -- one PR, one commit ---------------------------------------------------------


def test_pull_request_reads_both_check_shapes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rollup = [
        {
            "name": "tests\n" + "x" * 200,
            "status": "COMPLETED",
            "conclusion": "FAILURE",
            "detailsUrl": ACTIONS_URL,
        },
        {"context": "lint", "state": "SUCCESS", "detailsUrl": "https://evil.example"},
        {"name": "build", "status": "IN_PROGRESS", "conclusion": ""},
        {"name": "old", "status": "COMPLETED", "conclusion": ""},
    ]
    gh = Recorded(monkeypatch, _pr_node(state="OPEN", statusCheckRollup=rollup))

    detail = RealGhClient().pull_request(owner="o", repo="r", number=7)

    assert detail.state == "OPEN"
    assert detail.head_sha == "a" * 40
    first, *rest = detail.checks
    assert (first.outcome, first.url, first.failed) == ("FAILURE", ACTIONS_URL, True)
    assert first.name == "tests " + "x" * 94
    assert rest == [
        Check("lint", "SUCCESS", ""),
        Check("build", None, ""),
        Check("old", "UNKNOWN", ""),
    ]
    assert {"state", "statusCheckRollup", "title", "labels"} <= set(gh.fields())


def test_a_pr_without_checks_has_an_empty_tuple(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    Recorded(monkeypatch, _pr_node(state="OPEN", statusCheckRollup=[]))

    assert RealGhClient().pull_request(owner="o", repo="r", number=7).checks == ()


@pytest.mark.parametrize(
    "reply",
    [
        "not json",
        [],
        {},
        _pr_node(state="OPEN"),
        _pr_node(statusCheckRollup=None),
        _pr_node(statusCheckRollup=["junk"]),
    ],
)
def test_a_pr_view_without_its_checks_raises(
    monkeypatch: pytest.MonkeyPatch, reply: object
) -> None:
    Recorded(monkeypatch, reply)

    with pytest.raises(GitHubError):
        RealGhClient().pull_request(owner="o", repo="r", number=7)


def test_commit_checks_reads_the_rest_shape(monkeypatch: pytest.MonkeyPatch) -> None:
    run = {"name": "tests", "status": "completed", "conclusion": "success"}
    gh = Recorded(monkeypatch, {"total_count": 1, "check_runs": [run]})

    checks = RealGhClient().commit_checks(owner="o", repo="r", sha="abc")

    assert checks == (Check("tests", "SUCCESS", ""),)
    assert gh.argvs[0][2] == "repos/o/r/commits/abc/check-runs?per_page=100"


@pytest.mark.parametrize(
    "reply",
    [
        "not json",
        {},
        {"check_runs": []},
        {"total_count": 2, "check_runs": [{"name": "a"}]},
    ],
)
def test_commit_checks_that_are_not_all_there_raise(
    monkeypatch: pytest.MonkeyPatch, reply: object
) -> None:
    Recorded(monkeypatch, reply)

    with pytest.raises(GitHubError):
        RealGhClient().commit_checks(owner="o", repo="r", sha="abc")


# -- threads, reviews and comments ----------------------------------------------


def _said(login: str | None, body: str, **extra: object) -> dict[str, object]:
    author = {"login": login} if login else None
    return {"author": author, "body": body} | extra


def _thread(**overrides: object) -> dict[str, object]:
    thread: dict[str, object] = {
        "id": "T_1",
        "isResolved": False,
        "isOutdated": True,
        "path": "src/a.py",
        "line": None,
        "comments": {
            "totalCount": 2,
            "nodes": [
                _said("reviewer", "fix this", databaseId=11, url="u1"),
                _said("me", "done", createdAt="2026-10-24T02:00:00Z"),
            ],
        },
    }
    return thread | overrides


def _feedback(*threads: object, more: bool = False, reviews: object = ()) -> object:
    return _graphql(
        repository={
            "pullRequest": {
                "reviewThreads": {
                    "pageInfo": {"hasNextPage": more},
                    "nodes": list(threads),
                },
                "reviews": {"nodes": list(reviews)},  # type: ignore[call-overload]
            }
        }
    )


def test_review_feedback(monkeypatch: pytest.MonkeyPatch) -> None:
    review = _said(
        "reviewer",
        "summary",
        state="COMMENTED",
        databaseId=5,
        submittedAt="2026-10-24T01:00:00Z",
    )
    Recorded(monkeypatch, _feedback(_thread(), reviews=[review]))

    feedback = RealGhClient().review_feedback(owner="o", repo="r", number=7)

    (thread,) = feedback.threads
    assert (thread.id, thread.is_resolved, thread.is_outdated) == ("T_1", False, True)
    assert (thread.path, thread.line, thread.comment_count) == ("src/a.py", None, 2)
    assert thread.root == Comment(AuthoredText("reviewer", "fix this"), None, "u1", 11)
    assert thread.replies == (Comment(AuthoredText("me", "done"), T2, "", None),)
    (summary,) = feedback.summaries
    assert (summary.state, summary.comment.database_id) == ("COMMENTED", 5)
    assert summary.comment.created_at == T1


def test_every_thread_comment_is_asked_with_its_author() -> None:
    (thread,) = read_wire(
        GhWire(threads=[_thread()]),
        lambda gh: gh.review_feedback(owner="o", repo="r", number=7),
    ).threads

    authors = [comment.text.author for comment in (thread.root, *thread.replies)]
    assert authors == ["reviewer", "me"]


def test_a_failed_commit_status_is_asked_with_its_state() -> None:
    status = {"__typename": "StatusContext", "context": "deploy", "state": "ERROR"}
    wire = GhWire(prs=[wire_pr(7, statusCheckRollup=[status])], aggregate="FAILURE")

    failed = read_wire(wire, lambda gh: gh.prs_with_failed_ci(owner="o", repo="r"))

    assert [pr.number for pr in failed] == [7]


def test_the_issue_activity_query_selects_nothing_on_a_union() -> None:
    activity = read_wire(
        GhWire(), lambda gh: gh.issue_activity(owner="o", repo="r", number=1)
    )

    assert (activity.comments, activity.pr_linked_at) == ((), ())


def test_a_repository_named_like_a_number_is_still_a_name() -> None:
    wire = GhWire(issues=newest_issues(3), threads=[_thread()])

    def read(gh: RealGhClient) -> None:
        gh.open_issues(owner="true", repo="123")
        gh.prs_with_failed_ci(owner="true", repo="123")
        gh.review_feedback(owner="true", repo="123", number=7)
        gh.issue_activity(owner="true", repo="123", number=7)

    read_wire(wire, read)


def test_a_thread_without_a_root_has_no_author(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    empty = _thread(comments={"totalCount": 0, "nodes": []})
    Recorded(monkeypatch, _feedback(empty))

    (thread,) = RealGhClient().review_feedback(owner="o", repo="r", number=7).threads

    assert thread.root.text == AuthoredText(None, "")


@pytest.mark.parametrize(
    "reply",
    [
        {},
        _graphql(repository={"pullRequest": None}),
        _feedback(more=True),
        _feedback(_thread(isResolved=None)),
        _feedback(_thread(comments={"nodes": []})),
        _feedback("junk"),
    ],
    ids=["empty", "no-pr", "no-next-cursor", "no-resolved", "no-count", "junk"],
)
def test_review_feedback_that_is_not_all_there_raises(
    monkeypatch: pytest.MonkeyPatch, reply: object
) -> None:
    Recorded(monkeypatch, reply)

    with pytest.raises(GitHubError):
        RealGhClient().review_feedback(owner="o", repo="r", number=7)


def _page_of(thread_id: str, *, cursor: str | None) -> object:
    page = {"hasNextPage": cursor is not None, "endCursor": cursor}
    reviews = [_said("me", thread_id, state="COMMENTED", databaseId=1)]
    threads = {"pageInfo": page, "nodes": [_thread(id=thread_id)]}
    return _graphql(
        repository={
            "pullRequest": {"reviewThreads": threads, "reviews": {"nodes": reviews}}
        }
    )


def test_two_pages_of_threads_are_one_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    pages = (_page_of("T_1", cursor="c1"), _page_of("T_2", cursor=None))
    gh = Recorded(monkeypatch, *pages)

    feedback = RealGhClient().review_feedback(owner="o", repo="r", number=7)

    assert [thread.id for thread in feedback.threads] == ["T_1", "T_2"]
    assert [s.comment.text for s in feedback.summaries] == [AuthoredText("me", "T_1")]
    first, second = gh.argvs
    assert not any(arg.startswith("after=") for arg in first)
    assert second[second.index("after=c1") - 1] == "-f"


def test_a_cursor_that_does_not_move_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    Recorded(monkeypatch, _page_of("T_1", cursor="c1"))

    with pytest.raises(GitHubError, match="next page"):
        RealGhClient().review_feedback(owner="o", repo="r", number=7)


def _replied(*replies: Comment, count: int = 2) -> ReviewThread:
    root = Comment(AuthoredText("reviewer", "x"), T1, "", None)
    return ReviewThread("T", False, False, None, None, root, replies, count)


def test_has_reply_counts_or_asks_who_and_when() -> None:
    mine = Comment(AuthoredText("me", "done"), T2, "", None)
    theirs = Comment(AuthoredText("stranger", "me too"), T2, "", None)

    assert _replied(count=2).has_reply()
    assert not _replied(count=1).has_reply()
    assert _replied(mine).has_reply(by=TRUSTED, since=T2)
    assert not _replied(theirs).has_reply(by=TRUSTED, since=T1)
    # A reply that does not say when it was written cannot be newer than `since`.
    undated = Comment(AuthoredText("me", "done"), None, "", None)
    assert not _replied(undated).has_reply(by=TRUSTED, since=T1)
    assert not _replied(mine).has_reply(
        by=TRUSTED, since=datetime.max.replace(tzinfo=UTC)
    )


def test_comments_reads_both_surfaces_and_drops_empty_bodies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    view = {
        "reviews": [
            _said("me", "review", submittedAt="2026-10-24T01:00:00Z"),
            _said("me", "pending", submittedAt=None),
        ],
        "comments": [
            _said(None, "ghost", createdAt="2026-10-24T02:00:00"),
            _said("you", ""),
        ],
    }
    gh = Recorded(monkeypatch, view)

    found = RealGhClient().comments(owner="o", repo="r", number=1)

    assert [
        (c.text.author, c.text.text_from_anyone(), c.created_at) for c in found
    ] == [
        ("me", "review", T1),
        ("me", "pending", None),
        (None, "ghost", T2),  # a stamp without a zone is UTC
    ]
    assert gh.fields() == ["comments", "reviews"]


@pytest.mark.parametrize("reply", ["not json", {}, {"comments": []}])
def test_comments_that_are_not_all_there_raise(
    monkeypatch: pytest.MonkeyPatch, reply: object
) -> None:
    Recorded(monkeypatch, reply)

    with pytest.raises(GitHubError):
        RealGhClient().comments(owner="o", repo="r", number=1)


def test_inline_comments_flattens_the_pages(monkeypatch: pytest.MonkeyPatch) -> None:
    def entry(number: int) -> dict[str, object]:
        return {"id": number, "user": {"login": "me"}, "body": f"c{number}"}

    Recorded(monkeypatch, [[entry(1)], [entry(2)]])

    found = RealGhClient().inline_comments(owner="o", repo="r", number=1)

    assert [(c.database_id, c.text.author) for c in found] == [(1, "me"), (2, "me")]


@pytest.mark.parametrize("reply", ["not json", {}, [{}], [["junk"]]])
def test_inline_comments_that_cannot_be_read_raise(
    monkeypatch: pytest.MonkeyPatch, reply: object
) -> None:
    Recorded(monkeypatch, reply)

    with pytest.raises(GitHubError):
        RealGhClient().inline_comments(owner="o", repo="r", number=1)


def test_issue_activity(monkeypatch: pytest.MonkeyPatch) -> None:
    def linked(kind: str, key: str, subject: str) -> object:
        return {
            "__typename": kind,
            "createdAt": "2026-10-24T02:00:00Z",
            key: {"__typename": subject},
        }

    issue = {
        "comments": {"nodes": [_said("me", "on it", createdAt="2026-10-24T01:00:00Z")]},
        "timelineItems": {
            "nodes": [
                linked("CrossReferencedEvent", "source", "PullRequest"),
                linked("ConnectedEvent", "subject", "PullRequest"),
                linked("CrossReferencedEvent", "source", "Issue"),
            ]
        },
    }
    Recorded(monkeypatch, _graphql(repository={"issue": issue}))

    activity = RealGhClient().issue_activity(owner="o", repo="r", number=3)

    assert [(c.text.author, c.created_at) for c in activity.comments] == [("me", T1)]
    assert activity.pr_linked_at == (T2, T2)


@pytest.mark.parametrize(
    "reply", [{}, _graphql(repository={}), _graphql(repository={"issue": {}})]
)
def test_a_shapeless_issue_raises(
    monkeypatch: pytest.MonkeyPatch, reply: object
) -> None:
    Recorded(monkeypatch, reply)

    with pytest.raises(GitHubError):
        RealGhClient().issue_activity(owner="o", repo="r", number=3)


# -- search, repository, full lists ---------------------------------------------


def test_search_prs(monkeypatch: pytest.MonkeyPatch) -> None:
    node = {
        "number": 7,
        "title": "T",
        "url": "u",
        "createdAt": "c",
        "updatedAt": "d",
        "headRefName": "feature/x",
        "isCrossRepository": True,
        "author": {"login": "me"},
        "repository": {"nameWithOwner": "o/r"},
    }
    gh = Recorded(monkeypatch, _graphql(author={"nodes": [node, None, {}]}))

    (pr,) = RealGhClient().search_prs(["author"]).prs

    assert (pr.repo, pr.number, pr.author, pr.in_this_repo) == ("o/r", 7, "me", False)
    assert pr.title.text_from(TRUSTED) == "T"
    assert "isCrossRepository" in gh.query()


@pytest.mark.parametrize(
    ("reply", "code"),
    [({}, 0), (_graphql(), 0), (_graphql(author={}), 0), ({}, 1)],
)
def test_a_failed_search_raises(
    monkeypatch: pytest.MonkeyPatch, reply: object, code: int
) -> None:
    Recorded(monkeypatch, reply, code=code)

    with pytest.raises(GitHubError):
        RealGhClient().search_prs(["author"])


def test_repo_info(monkeypatch: pytest.MonkeyPatch) -> None:
    Recorded(monkeypatch, {"clone_url": "https://x/r.git", "default_branch": "dev"})

    info = RealGhClient().repo_info(owner="o", repo="r")

    assert info == RepositoryInfo("https://x/r.git", "dev")


@pytest.mark.parametrize(("reply", "code"), [("not json", 0), ([], 0), ({}, 1)])
def test_a_repository_that_cannot_be_read_raises(
    monkeypatch: pytest.MonkeyPatch, reply: object, code: int
) -> None:
    Recorded(monkeypatch, reply, code=code)

    with pytest.raises(GitHubError):
        RealGhClient().repo_info(owner="o", repo="r")


def _untrusted_text_readers() -> set[str]:
    """Every "module.function" outside `github` that reads text without naming who is
    trusted, or reaches past `AuthoredText` for it."""
    readers: set[str] = set()
    for path in Path(herdr_routines.__file__).resolve().parent.glob("*.py"):
        if path.stem == "github":
            continue
        for function in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(function, ast.FunctionDef) and any(
                isinstance(node, ast.Attribute)
                and node.attr in ("text_from_anyone", "_text")
                for node in ast.walk(function)
            ):
                readers.add(f"{path.stem}.{function.name}")
    return readers


def test_only_these_read_text_without_naming_who_is_trusted() -> None:
    """Reading text from anyone is a decision, not a convenience: a new caller has to be
    added here, where a reviewer sees it."""
    assert _untrusted_text_readers() == {
        "auto_fix.event_title",
        "cli._review_scan_json_rows",
        "gates._body",
    }


# -- reads made from a checkout ---------------------------------------------------------


def _gh_prints(
    monkeypatch: pytest.MonkeyPatch, stdout: str, *, returncode: int = 0
) -> list[tuple[list[str], object]]:
    """`gh` answers `stdout`; the returned list records each argv and its directory."""
    calls: list[tuple[list[str], object]] = []

    def run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append((argv, kwargs["cwd"]))
        return subprocess.CompletedProcess(argv, returncode, stdout, "boom")

    monkeypatch.setattr(subprocess, "run", run)
    return calls


def test_own_open_prs_are_this_accounts_from_this_repository(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    mine = {"headRefName": "auto/a", "title": "A", "body": None}
    calls = _gh_prints(
        monkeypatch,
        json.dumps(
            [
                mine | {"isCrossRepository": False},
                mine | {"isCrossRepository": True},
                mine,
                "not a PR",
            ]
        ),
    )

    assert own_open_prs(tmp_path) == (OwnPR(head_ref="auto/a", title="A", body=""),)
    [(argv, cwd)] = calls
    assert argv[argv.index("--author") + 1] == "@me"
    assert cwd == tmp_path


def test_open_pr_paths_leaves_out_forks(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _gh_prints(
        monkeypatch,
        json.dumps(
            [
                {"isCrossRepository": False, "files": [{"path": "a"}, {}, "x"]},
                {"isCrossRepository": True, "files": [{"path": "b"}]},
                {"isCrossRepository": False},
            ]
        ),
    )

    assert open_pr_paths(tmp_path) == frozenset({"a"})


def test_merged_prs_keeps_every_pr_of_a_branch_name(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _gh_prints(
        monkeypatch,
        json.dumps(
            [
                {"headRefName": "auto/a", "headRefOid": "1", "mergedAt": "t"},
                {"headRefName": "auto/a", "headRefOid": None},
                {"headRefOid": "2"},
            ]
        ),
    )

    assert merged_prs(tmp_path) == {
        "auto/a": [MergedPr("1", "t"), MergedPr(None, None)]
    }


@pytest.mark.parametrize(
    ("stdout", "expected"),
    [
        ("[]", False),
        ('[{"isCrossRepository": false}]', True),
        ('[{"isCrossRepository": true}]', False),
        ("[{}]", False),
    ],
    ids=["none", "own", "fork", "does-not-say"],
)
def test_has_open_pr(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, stdout: str, expected: bool
) -> None:
    _gh_prints(monkeypatch, stdout)

    assert has_open_pr(tmp_path, "auto/a") is expected


@pytest.mark.parametrize(
    ("stdout", "returncode"),
    [("[]", 1), ("not json", 0), ("{}", 0)],
    ids=["gh-fails", "not-json", "not-a-list"],
)
@pytest.mark.parametrize(
    "read",
    [own_open_prs, open_pr_paths, merged_prs, partial(has_open_pr, branch="b")],
    ids=["own", "paths", "merged", "has-open"],
)
def test_a_checkout_read_without_an_answer_raises(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    read: Callable[[Path], object],
    stdout: str,
    returncode: int,
) -> None:
    _gh_prints(monkeypatch, stdout, returncode=returncode)

    with pytest.raises(GitHubError):
        read(tmp_path)


def test_a_full_list_of_own_prs_is_warned_about(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    _gh_prints(monkeypatch, json.dumps([{"isCrossRepository": False}] * 30))

    own_open_prs(tmp_path)

    assert "own open PRs stops at 30" in caplog.text


def _gh_lists(
    monkeypatch: pytest.MonkeyPatch, pr: dict[str, object], *, files_code: int = 0
) -> list[list[str]]:
    """`gh pr list` answers `pr`, and `gh api` answers two paths, one per line."""
    calls: list[list[str]] = []

    def run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        if argv[1] == "api":
            return subprocess.CompletedProcess(argv, files_code, "a\nb\n", "boom")
        return subprocess.CompletedProcess(argv, 0, json.dumps([pr]), "")

    monkeypatch.setattr(subprocess, "run", run)
    return calls


LONG_PR: dict[str, object] = {
    "number": 323,
    "isCrossRepository": False,
    "changedFiles": 2,
    "files": [{"path": "a"}],
}


def test_open_pr_paths_reads_the_rest_of_a_cut_file_list(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls = _gh_lists(monkeypatch, LONG_PR)

    assert open_pr_paths(tmp_path) == frozenset({"a", "b"})

    listing, files = calls
    assert "changedFiles" in listing[listing.index("--json") + 1].split(",")
    assert files[:3] == ["gh", "api", "--paginate"]
    assert files[3].startswith("repos/{owner}/{repo}/pulls/323/files")


@pytest.mark.parametrize(
    "pr",
    [LONG_PR | {"changedFiles": 1}, LONG_PR | {"isCrossRepository": True}],
    ids=["complete-list", "fork"],
)
def test_open_pr_paths_asks_once(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, pr: dict[str, object]
) -> None:
    calls = _gh_lists(monkeypatch, pr)

    open_pr_paths(tmp_path)

    assert len(calls) == 1


@pytest.mark.parametrize(
    ("pr", "code"), [(LONG_PR, 1), (LONG_PR | {"number": None}, 0)]
)
def test_a_cut_file_list_that_cannot_be_completed_raises(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    pr: dict[str, object],
    code: int,
) -> None:
    _gh_lists(monkeypatch, pr, files_code=code)

    with pytest.raises(GitHubError):
        open_pr_paths(tmp_path)
