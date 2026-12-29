"""The one fake `GhClient`: it holds typed facts and answers from them.

A read the test did not configure raises `AssertionError`, not `GitHubError`, so a test
cannot pass because code swallowed an unexpected call. `fail={"method"}` makes that method
raise `GitHubError`, and `on={"method": function}` scripts an answer.
"""

from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, cast

from herdr_routines.github import (
    AuthoredText,
    Check,
    Comment,
    GitHubError,
    Issue,
    IssueActivity,
    PullRequest,
    PullRequestDetail,
    RepositoryInfo,
    ReviewFeedback,
    ReviewSearch,
    ReviewSelectMode,
    ReviewSummary,
    ReviewThread,
)

VIEWER = "testuser"


def sha(number: int) -> str:
    """A well-formed head commit, one per PR number."""
    return f"{number:040x}"


def check(name: str = "ci", outcome: str | None = "FAILURE", url: str = "") -> Check:
    return Check(name, outcome, url)


def pr(
    number: int,
    *,
    head_ref: str | None = None,
    head_sha: str | None = "",
    author: str | None = VIEWER,
    bot: bool = False,
    draft: bool = False,
    in_this_repo: bool = True,
    labels: tuple[str, ...] | None = (),
    title: str | None = None,
    state: str = "OPEN",
    checks: Iterable[Check] = (),
    url: str | None = None,
) -> PullRequestDetail:
    """An open PR from an ``auto/`` branch of this repository, by the viewer."""
    return PullRequestDetail(
        number=number,
        url=f"https://github.com/test/repo/pull/{number}" if url is None else url,
        title=AuthoredText(author, f"PR {number}" if title is None else title),
        head_ref=f"auto/branch-{number}" if head_ref is None else head_ref,
        head_sha=sha(number) if head_sha == "" else head_sha,
        author=author,
        author_is_bot=bot,
        is_draft=draft,
        in_this_repo=in_this_repo,
        labels=labels,
        state=state,
        checks=tuple(checks),
    )


def comment(
    author: str | None = VIEWER,
    body: str = "",
    *,
    at: datetime | None = None,
    url: str = "",
    database_id: int | None = None,
) -> Comment:
    return Comment(AuthoredText(author, body), at, url, database_id)


def thread(
    thread_id: str = "T1",
    body: str = "please fix",
    *,
    author: str | None = VIEWER,
    resolved: bool = False,
    outdated: bool = False,
    path: str | None = None,
    line: int | None = None,
    url: str = "",
    database_id: int | None = None,
    replies: Sequence[Comment] = (),
    count: int | None = None,
) -> ReviewThread:
    return ReviewThread(
        id=thread_id,
        is_resolved=resolved,
        is_outdated=outdated,
        path=path,
        line=line,
        root=comment(author, body, url=url, database_id=database_id),
        replies=tuple(replies),
        comment_count=1 + len(replies) if count is None else count,
    )


def feedback(
    *threads: ReviewThread, summaries: Sequence[ReviewSummary] = ()
) -> ReviewFeedback:
    return ReviewFeedback(threads=threads, summaries=tuple(summaries))


def issue(
    number: int,
    *,
    author: str | None = VIEWER,
    title: str | None = None,
    labels: tuple[str, ...] | None = (),
) -> Issue:
    text = f"Issue {number}" if title is None else title
    return Issue(number, AuthoredText(author, text), author, labels)


# One answer for every PR, or one per PR, keyed by number or by "owner/repo#N".
type PerPr[T] = T | Mapping[int, T] | Mapping[str, T]

_MISSING = object()


# Slots, so a test that sets an attribute the fake does not read fails.
@dataclass(slots=True)
class FakeGitHub:
    login: str = VIEWER
    # Serves `open_prs`, both `pull_request` reads and `prs_with_failed_ci`.
    prs: Sequence[PullRequestDetail] | None = None
    issues: Sequence[Issue] | None = None
    threads: PerPr[ReviewFeedback] | None = None
    posted: PerPr[Sequence[Comment]] | None = None
    inline: PerPr[Sequence[Comment]] | None = None
    activity: PerPr[IssueActivity] | None = None
    search: ReviewSearch | None = None
    repos: Mapping[str, RepositoryInfo] | None = None
    commit_runs: Sequence[Check] | None = None
    created_pr: int | None = None
    fail: set[str] = field(default_factory=set)
    on: dict[str, Callable[..., object]] = field(default_factory=dict)
    # What was called, as "method" or "method:<PR number or sha>".
    calls: list[str] = field(default_factory=list)
    # What was written: every review post tried, the ones that landed, and every write
    # that landed, in order, as "post", "label:<name>" or "unlabel:<name>".
    attempts: list[dict[str, Any]] = field(default_factory=list)
    reviews: list[dict[str, Any]] = field(default_factory=list)
    events: list[str] = field(default_factory=list)
    search_calls: list[tuple[tuple[str, ...], int]] = field(default_factory=list)
    repo_info_calls: list[tuple[str, str]] = field(default_factory=list)
    list_calls: list[tuple[str, str]] = field(default_factory=list)
    comment_calls: list[tuple[str, str, int]] = field(default_factory=list)
    labels_added: list[tuple[int, str]] = field(default_factory=list)
    labels_removed: list[tuple[int, str]] = field(default_factory=list)
    created: list[dict[str, Any]] = field(default_factory=list)

    def _call(self, method: str, subject: object = None, /, **kwargs: object) -> object:
        self.calls.append(method if subject is None else f"{method}:{subject}")
        if method in self.fail:
            raise GitHubError(f"{method} failed: rate limit exceeded")
        scripted = self.on.get(method)
        return _MISSING if scripted is None else scripted(**kwargs)

    def _need[T](self, value: T | None, method: str) -> T:
        if value is None:
            raise AssertionError(f"FakeGitHub has no answer for {method}")
        return value

    def _for_pr[T](
        self, value: PerPr[T] | None, owner: str, repo: str, number: int, method: str
    ) -> T:
        found = self._need(value, method)
        if not isinstance(found, Mapping):
            return cast(T, found)
        key = f"{owner}/{repo}#{number}"
        by_pr = cast(Mapping[str | int, T], found)
        for known in (key, number):
            if known in by_pr:
                return by_pr[known]
        if isinstance(found, defaultdict):
            return found[key]
        raise AssertionError(f"FakeGitHub has no answer for {method} of {key}")

    # -- reads ------------------------------------------------------------------

    def api_user(self) -> str:
        answer = self._call("api_user")
        return self.login if answer is _MISSING else _typed(answer, str)

    def open_prs(self, *, owner: str, repo: str) -> tuple[PullRequest, ...]:
        self.list_calls.append((owner, repo))
        answer = self._call("open_prs")
        if answer is not _MISSING:
            return tuple(_typed(answer, tuple))
        return tuple(self._need(self.prs, "open_prs"))

    def prs_with_failed_ci(self, *, owner: str, repo: str) -> tuple[PullRequest, ...]:
        answer = self._call("prs_with_failed_ci")
        if answer is not _MISSING:
            return tuple(_typed(answer, tuple))
        prs = self._need(self.prs, "prs_with_failed_ci")
        return tuple(p for p in prs if any(c.failed for c in p.checks))

    def open_issues(self, *, owner: str, repo: str) -> tuple[Issue, ...]:
        answer = self._call("open_issues")
        if answer is not _MISSING:
            return tuple(_typed(answer, tuple))
        return tuple(self._need(self.issues, "open_issues"))

    def pull_request(self, *, owner: str, repo: str, number: int) -> PullRequestDetail:
        answer = self._call("pull_request", number, number=number)
        if answer is not _MISSING:
            return _typed(answer, PullRequestDetail)
        prs = self._need(self.prs, "pull_request")
        found = next((p for p in prs if p.number == number), None)
        return self._need(found, f"pull_request of #{number}")

    def pull_request_without_checks(
        self, *, owner: str, repo: str, number: int
    ) -> PullRequest:
        answer = self._call("pull_request_without_checks", number, number=number)
        if answer is not _MISSING:
            return _typed(answer, PullRequest)
        prs = self._need(self.prs, "pull_request_without_checks")
        found = next((p for p in prs if p.number == number), None)
        return self._need(found, f"pull_request_without_checks of #{number}")

    def commit_checks(self, *, owner: str, repo: str, sha: str) -> tuple[Check, ...]:
        answer = self._call("commit_checks", sha, sha=sha)
        if answer is not _MISSING:
            return tuple(_typed(answer, tuple))
        return tuple(self._need(self.commit_runs, "commit_checks"))

    def review_feedback(self, *, owner: str, repo: str, number: int) -> ReviewFeedback:
        answer = self._call("review_feedback", number, number=number)
        if answer is not _MISSING:
            return _typed(answer, ReviewFeedback)
        return self._for_pr(self.threads, owner, repo, number, "review_feedback")

    def comments(self, *, owner: str, repo: str, number: int) -> tuple[Comment, ...]:
        self.comment_calls.append((owner, repo, number))
        answer = self._call("comments", number, owner=owner, repo=repo, number=number)
        if answer is not _MISSING:
            return tuple(_typed(answer, tuple))
        return tuple(self._for_pr(self.posted, owner, repo, number, "comments"))

    def inline_comments(
        self, *, owner: str, repo: str, number: int
    ) -> tuple[Comment, ...]:
        answer = self._call("inline_comments", number, number=number)
        if answer is not _MISSING:
            return tuple(_typed(answer, tuple))
        return tuple(self._for_pr(self.inline, owner, repo, number, "inline_comments"))

    def issue_activity(self, *, owner: str, repo: str, number: int) -> IssueActivity:
        answer = self._call("issue_activity", number, number=number)
        if answer is not _MISSING:
            return _typed(answer, IssueActivity)
        return self._for_pr(self.activity, owner, repo, number, "issue_activity")

    def search_prs(
        self, modes: Sequence[ReviewSelectMode], limit: int = 100
    ) -> ReviewSearch:
        self.search_calls.append((tuple(modes), limit))
        answer = self._call("search_prs", modes=modes, limit=limit)
        if answer is not _MISSING:
            return _typed(answer, ReviewSearch)
        return self._need(self.search, "search_prs")

    def repo_info(self, *, owner: str, repo: str) -> RepositoryInfo:
        self.repo_info_calls.append((owner, repo))
        answer = self._call("repo_info", f"{owner}/{repo}", owner=owner, repo=repo)
        if answer is not _MISSING:
            return _typed(answer, RepositoryInfo)
        repos = self._need(self.repos, "repo_info")
        return self._need(repos.get(f"{owner}/{repo}"), f"repo_info of {owner}/{repo}")

    # -- writes -----------------------------------------------------------------

    def pr_create(
        self, *, owner: str, repo: str, branch: str, title: str, body: str
    ) -> int:
        request: dict[str, object] = {
            "owner": owner,
            "repo": repo,
            "branch": branch,
            "title": title,
        }
        answer = self._call("pr_create", **request, body=body)
        self.created.append(request | {"body": body})
        if answer is not _MISSING:
            return _typed(answer, int)
        return self._need(self.created_pr, "pr_create")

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
        review = {
            "owner": owner,
            "repo": repo,
            "number": number,
            "commit_id": commit_id,
            "body": body,
            "comments": [dict(c) for c in comments],
        }
        self.attempts.append(review)
        self._call("pr_review_create", number, **review)
        self.reviews.append(review)
        self.events.append("post")
        if isinstance(self.posted, dict):
            # A landed review can be read back.
            key = f"{owner}/{repo}#{number}"
            landed = comment(self.login, body, at=datetime.now(UTC))
            self.posted[key] = (*self.posted.get(key, ()), landed)

    def pr_add_label(self, *, owner: str, repo: str, number: int, label: str) -> None:
        self._call("pr_add_label", number, number=number, label=label)
        self.labels_added.append((number, label))
        self.events.append(f"label:{label}")

    def pr_remove_label(
        self, *, owner: str, repo: str, number: int, label: str
    ) -> None:
        self._call("pr_remove_label", number, number=number, label=label)
        self.labels_removed.append((number, label))
        self.events.append(f"unlabel:{label}")


def _typed[T](value: object, kind: type[T]) -> T:
    """What a scripted function returned, checked."""
    if not isinstance(value, kind):
        raise TypeError(f"a scripted answer should be a {kind.__name__}: {value!r}")
    return value
