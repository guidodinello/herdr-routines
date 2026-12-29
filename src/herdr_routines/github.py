"""Facts read from GitHub.

`GhClient` answers in typed facts. The `gh` commands, GraphQL text, field names, the two
check shapes and the login shapes stay inside this module. A read that has no answer raises
`GitHubError`: "could not read" never looks like "nothing there". Text somebody wrote on
GitHub is an `AuthoredText`, so reaching it means saying whose text is accepted. The one
exception is `OwnPR`, whose listing already holds the author to this account.

`GhClient` reads of one repository are named by owner and repository (`api_user` and
`search_prs` are about the account). The reads at the end of the module are for callers
that have a checkout instead, where `gh` picks the repository from it.

A leaf module (it imports no sibling), so any module can depend on it.
"""

import json
import logging
import re
import subprocess
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal, Protocol, Self

log = logging.getLogger(__name__)


# Recognized values for a `my_open_prs` job's `select` list (issues 055, 076). "author" is the
# default-worthy one; "review_requested" is opt-in because it puts the routine in someone
# else's PR queue.
ReviewSelectMode = Literal["author", "review_requested"]

# The check outcomes that mean the code is at fault, so someone has to fix it. CANCELLED
# (CI cancels superseded runs), STALE (set by GitHub) and ACTION_REQUIRED (waits for a
# human) are not.
FAILING_CI_STATES = frozenset({"FAILURE", "ERROR", "TIMED_OUT", "STARTUP_FAILURE"})


# The branch every pipeline PR is opened against (the pipeline's human merge gate is
# `main`; `pipeline-launch.sh` never pushed elsewhere). A module constant rather than a
# parameter because there is exactly one caller (stage 5) and one correct answer.
DEFAULT_PR_BASE = "main"


# GitHub's ceiling on search results. Defined here, next to the qualifiers, because the
# GhClient protocol's `search_prs` default is evaluated at class-definition time.
REVIEW_SEARCH_MAX_RESULTS = 100
REVIEW_SEARCH_QUALIFIERS: dict[str, str] = {
    "author": "is:pr is:open archived:false draft:false author:@me",
    "review_requested": "is:pr is:open archived:false draft:false review-requested:@me",
}

# The most entries one read asks for. A list that comes back full is warned about.
OPEN_PRS_LIMIT = 100
_REVIEW_SUMMARIES_LIMIT = 100
_CHECK_RUNS_LIMIT = 100
# `gh pr list`'s own default, for the listing that passes no `--limit`.
_OWN_PRS_LIMIT = 30
_OPEN_PR_PATHS_LIMIT = 200
_MERGED_PRS_LIMIT = 500

_TIMEOUT_S = 30.0

# A thread is replied to when it holds the root comment and at least one more.
MIN_REPLIED_COMMENT_COUNT = 2


class GitHubError(RuntimeError):
    """GitHub could not be read or written: `gh` failed, timed out or is missing, or the
    reply does not have the expected shape. Never means "nothing there"."""


class ReviewRejectedError(GitHubError):
    """GitHub refused the review payload (HTTP 422): nothing was posted."""


@dataclass(frozen=True, slots=True)
class TrustedAuthors:
    """The logins whose PRs and text an unattended agent may act on. Build it with `of`."""

    _logins: frozenset[str]

    @classmethod
    def of(cls, configured: Iterable[str], *, viewer_login: str) -> Self:
        """The configured ``trusted_review_authors`` (``config.DEFAULT_TRUSTED_REVIEW_AUTHORS``
        when unset) plus the authenticated `gh` user, who is resolved at runtime rather than
        written into config."""
        logins = (*configured, viewer_login)
        return cls(frozenset(n.strip().casefold() for n in logins if n.strip()))

    def trusts(self, login: str | None) -> bool:
        """Case-insensitive, as GitHub logins are. A deleted ("ghost") account has no login
        and is never trusted."""
        return login is not None and login.casefold() in self._logins

    @property
    def logins(self) -> list[str]:
        """The trusted logins as compared: lower case, each once, sorted."""
        return sorted(self._logins)


@dataclass(frozen=True, slots=True)
class AuthoredText:
    """Text somebody wrote on GitHub. It is left out of `repr`, so a log line cannot carry
    it by accident."""

    author: str | None  # None for a deleted account
    _text: str = field(repr=False)

    def text_from(self, trusted: TrustedAuthors) -> str | None:
        """The text, or None when its author is not trusted. "" is a trusted, empty text."""
        return self._text if trusted.trusts(self.author) else None

    def text_from_anyone(self) -> str:
        """The text whoever wrote it. Never for a prompt or an eligibility decision,
        with two exceptions where the poll has already settled the author: the job's
        `match.author` names them (the owner's own decision to act on them), or it is an
        issue event, which the poll limits to trusted authors otherwise."""
        return self._text


@dataclass(frozen=True, slots=True)
class Check:
    """One check of a commit, from either of GitHub's two shapes."""

    name: str  # one short printable line
    outcome: str | None  # None while it runs; "UNKNOWN" when it finished without one
    url: str  # the Actions run or job, "" for any other check

    @property
    def failed(self) -> bool:
        """The one definition of a failed check."""
        return self.outcome in FAILING_CI_STATES


@dataclass(frozen=True, slots=True)
class PullRequest:
    """What every PR read carries."""

    number: int
    url: str
    title: AuthoredText
    head_ref: str
    head_sha: str | None  # None when GitHub gave no head commit
    author: str | None
    author_is_bot: bool
    is_draft: bool
    # Whether the head branch lives in this repository. A fork chooses its own branch names,
    # so only an explicit answer counts.
    in_this_repo: bool
    labels: tuple[str, ...] | None  # None when unreadable, which is not "no labels"


@dataclass(frozen=True, slots=True)
class PullRequestDetail(PullRequest):
    """One PR read on its own, with its checks."""

    state: str  # "OPEN", "CLOSED", "MERGED", or "" when GitHub gave none
    checks: tuple[Check, ...]  # () means the PR has none, never "not read"


@dataclass(frozen=True, slots=True)
class Comment:
    text: AuthoredText
    created_at: datetime | None  # None for a pending review
    url: str
    database_id: int | None


@dataclass(frozen=True, slots=True)
class ReviewThread:
    """An inline review thread."""

    id: str
    is_resolved: bool
    is_outdated: bool
    path: str | None
    line: int | None
    root: Comment
    replies: tuple[Comment, ...]  # the first 99
    comment_count: int  # GitHub's own total, root included

    def has_reply(
        self, *, by: TrustedAuthors | None = None, since: datetime | None = None
    ) -> bool:
        """The one definition of "replied to". With no filter: there is a second comment.
        With `by` and `since`: a reply by a trusted author created at or after `since`."""
        if by is None and since is None:
            return self.comment_count >= MIN_REPLIED_COMMENT_COUNT
        return any(
            (by is None or by.trusts(reply.text.author))
            and (
                since is None
                or (reply.created_at is not None and reply.created_at >= since)
            )
            for reply in self.replies
        )


@dataclass(frozen=True, slots=True)
class ReviewSummary:
    comment: Comment
    state: str | None  # "APPROVED", "COMMENTED", "PENDING", ...


@dataclass(frozen=True, slots=True)
class ReviewFeedback:
    threads: tuple[ReviewThread, ...]
    summaries: tuple[ReviewSummary, ...]


@dataclass(frozen=True, slots=True)
class Issue:
    number: int
    title: AuthoredText
    author: str | None
    labels: tuple[str, ...] | None


@dataclass(frozen=True, slots=True)
class IssueActivity:
    comments: tuple[Comment, ...]
    # When a PR was cross-referenced or connected to the issue.
    pr_linked_at: tuple[datetime, ...]


@dataclass(frozen=True, slots=True)
class RepositoryInfo:
    clone_url: str | None
    default_branch: str | None


@dataclass(frozen=True, slots=True)
class ReviewPR:
    """One open PR returned by a review search, before skip/guard filtering."""

    number: int
    title: AuthoredText
    url: str
    created_at: str
    updated_at: str
    head_ref: str
    author: str | None  # None for a deleted ("ghost") author
    repo: str  # base repo "owner/name" (repository.nameWithOwner)
    in_this_repo: bool
    mode: ReviewSelectMode  # the selected mode alias that returned it


@dataclass(frozen=True, slots=True)
class ReviewSearch:
    """The batched search result: nodes plus the modes that hit the search ``limit``
    (recorded as ``truncated_modes`` — phase A does not paginate)."""

    prs: tuple[ReviewPR, ...]
    truncated_modes: tuple[ReviewSelectMode, ...] = ()


class GhClient(Protocol):
    """GitHub as this tool sees it. Every method raises `GitHubError` when GitHub gives no
    answer: no read returns None or an empty result for a failure."""

    def api_user(self) -> str:
        """The authenticated user's login."""
        ...

    def open_prs(self, *, owner: str, repo: str) -> tuple[PullRequest, ...]:
        """At most `OPEN_PRS_LIMIT` open PRs."""
        ...

    def prs_with_failed_ci(self, *, owner: str, repo: str) -> tuple[PullRequest, ...]:
        """The open PRs with a failed check (`Check.failed`), from one read. Where GitHub
        cut a PR's list of checks short and none listed failed, its own verdict on all of
        them decides."""
        ...

    def open_issues(self, *, owner: str, repo: str) -> tuple[Issue, ...]:
        """Every open issue, newest first. Raises when a page cannot be read: an issue
        left out would later look new."""
        ...

    def pull_request(
        self, *, owner: str, repo: str, number: int
    ) -> PullRequestDetail: ...

    def pull_request_without_checks(
        self, *, owner: str, repo: str, number: int
    ) -> PullRequest:
        """The PR for a caller that needs no CI checks. A token may be allowed to read a
        private PR but not its checks, and `pull_request` fails for it."""
        ...

    def commit_checks(self, *, owner: str, repo: str, sha: str) -> tuple[Check, ...]:
        """Every check run of one commit (commit statuses are not check runs)."""
        ...

    def review_feedback(self, *, owner: str, repo: str, number: int) -> ReviewFeedback:
        """The PR's review threads, every page of them, and its review summaries. Raises
        when a page cannot be read: a thread nobody read must not look like a thread that
        is not there."""
        ...

    def comments(self, *, owner: str, repo: str, number: int) -> tuple[Comment, ...]:
        """The PR's review summaries and conversation comments that have a body."""
        ...

    def inline_comments(
        self, *, owner: str, repo: str, number: int
    ) -> tuple[Comment, ...]:
        """Every inline review comment on the PR, which `comments` does not include."""
        ...

    def issue_activity(self, *, owner: str, repo: str, number: int) -> IssueActivity:
        """The issue's latest comments and the latest PRs linked to it."""
        ...

    def search_prs(
        self, modes: Sequence[ReviewSelectMode], limit: int = REVIEW_SEARCH_MAX_RESULTS
    ) -> ReviewSearch:
        """One batched search, one alias per selected mode. Raises ``ValueError`` for a
        ``limit`` below 1 or above ``REVIEW_SEARCH_MAX_RESULTS``."""
        ...

    def repo_info(self, *, owner: str, repo: str) -> RepositoryInfo: ...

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
        """Post one ``COMMENT`` review (REST ``pulls/{n}/reviews``) with ``body`` and
        the given inline ``comments``. Raises ``ReviewRejectedError`` when GitHub answered
        422 (for example an inline comment on a line outside the diff), so nothing was
        posted, and plain ``GitHubError`` on any other failure, where the review may have
        landed (a timeout)."""
        ...

    def pr_add_label(self, *, owner: str, repo: str, number: int, label: str) -> None:
        """Add one existing label to the PR. A label the repo does not have is a failure."""
        ...

    def pr_remove_label(
        self, *, owner: str, repo: str, number: int, label: str
    ) -> None:
        """Remove one label from the PR."""
        ...

    def pr_create(
        self, *, owner: str, repo: str, branch: str, title: str, body: str
    ) -> int:
        """Open a PR from ``branch`` and return its number. Stage 5 of the pipeline (issue
        056 phase C) turns a failure into a gate-5 failure hours later, so it must never be
        a silent no-op."""
        ...


# `gh api` prints an HTTP failure to stderr as `gh: <message> (HTTP <status>)`.
_GH_HTTP_422 = "(HTTP 422)"

_PR_FIELDS = (
    "number,url,title,headRefName,headRefOid,author,isDraft,isCrossRepository,labels"
)

_CHECK_CONTEXT_FIELDS = (
    "__typename "
    "... on CheckRun { name status conclusion detailsUrl } "
    "... on StatusContext { context state targetUrl }"
)

_FAILED_CI_QUERY = f"""
query($owner: String!, $repo: String!) {{
  repository(owner: $owner, name: $repo) {{
    pullRequests(first: {OPEN_PRS_LIMIT}, states: OPEN) {{
      nodes {{
        number url title headRefName headRefOid isDraft isCrossRepository
        author {{ __typename login }}
        labels(first: 20) {{ nodes {{ name }} }}
        statusCheckRollup {{
          state
          contexts(first: 100) {{
            pageInfo {{ hasNextPage }}
            nodes {{ {_CHECK_CONTEXT_FIELDS} }}
          }}
        }}
      }}
    }}
  }}
}}
"""

_OPEN_ISSUES_QUERY = """
query($owner: String!, $repo: String!, $after: String) {
  repository(owner: $owner, name: $repo) {
    issues(states: OPEN, first: 100, after: $after,
           orderBy: {field: CREATED_AT, direction: DESC}) {
      pageInfo { hasNextPage endCursor }
      nodes { number title author { login } labels(first: 10) { nodes { name } } }
    }
  }
}
"""

# `gh api repos/.../threads` 404s (verified against a live PR): GraphQL is the only route to
# per-thread resolution state. 100 is GitHub's page ceiling.
_REVIEW_FEEDBACK_QUERY = f"""
query($owner: String!, $repo: String!, $number: Int!, $after: String) {{
  repository(owner: $owner, name: $repo) {{
    pullRequest(number: $number) {{
      reviewThreads(first: 100, after: $after) {{
        pageInfo {{ hasNextPage endCursor }}
        nodes {{
          id
          isResolved
          isOutdated
          path
          line
          comments(first: 100) {{
            totalCount
            nodes {{ databaseId author {{ login }} body url createdAt }}
          }}
        }}
      }}
      reviews(first: {_REVIEW_SUMMARIES_LIMIT}) {{
        nodes {{ databaseId state author {{ login }} body url submittedAt }}
      }}
    }}
  }}
}}
"""

# `last:` (not `first:`) because GitHub returns connections oldest-first, and only recent
# activity is asked about.
_ISSUE_ACTIVITY_QUERY = """
query($owner: String!, $repo: String!, $number: Int!) {
  repository(owner: $owner, name: $repo) {
    issue(number: $number) {
      comments(last: 100) {
        nodes { databaseId author { login } body url createdAt }
      }
      timelineItems(last: 100, itemTypes: [CROSS_REFERENCED_EVENT, CONNECTED_EVENT]) {
        nodes {
          __typename
          ... on CrossReferencedEvent {
            createdAt
            source { __typename ... on PullRequest { number } }
          }
          ... on ConnectedEvent {
            createdAt
            subject { __typename ... on PullRequest { number } }
          }
        }
      }
    }
  }
}
"""

_REVIEW_NODE_FIELDS = (
    "number title url createdAt updatedAt headRefName isCrossRepository "
    "author { login } repository { nameWithOwner }"
)


def _run_gh(
    argv: list[str],
    *,
    timeout_s: float,
    stdin: str | None = None,
    cwd: Path | None = None,
) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            argv,
            input=stdin,
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
            cwd=cwd,
        )
    except subprocess.TimeoutExpired:
        return 124, "", "gh timed out"
    except OSError as e:
        return 127, "", f"could not run gh: {e}"
    return proc.returncode, proc.stdout, proc.stderr


def _output(result: tuple[int, str, str], what: str) -> str:
    exit_code, stdout, stderr = result
    if exit_code != 0:
        raise GitHubError(f"{what} failed: {stderr.strip()}")
    return stdout


def _decoded(stdout: str, what: str) -> object:
    try:
        return json.loads(stdout)
    except json.JSONDecodeError as e:
        raise GitHubError(f"{what} returned undecodable JSON: {e}") from e


class RealGhClient:
    """`GhClient` over the `gh` CLI."""

    def __init__(self, *, timeout_s: float = _TIMEOUT_S) -> None:
        self._timeout_s = timeout_s

    def _run(
        self, argv: list[str], *, stdin: str | None = None
    ) -> tuple[int, str, str]:
        return _run_gh(argv, timeout_s=self._timeout_s, stdin=stdin)

    def _gh(self, argv: list[str], *, what: str) -> str:
        return _output(self._run(argv), what)

    def _json(self, argv: list[str], *, what: str) -> object:
        return _decoded(self._gh(argv, what=what), what)

    def _graphql(
        self, query: str, *, after: str | None = None, **variables: str | int
    ) -> Mapping[str, object]:
        """The `data` object of one `gh api graphql` call."""
        argv = ["gh", "api", "graphql"]
        for name, value in variables.items():
            # `-F` types a value by its looks, so a repository named `123` would be
            # sent as a number. Only a number goes that way.
            argv += ["-F" if isinstance(value, int) else "-f", f"{name}={value}"]
        if after is not None:
            # `-f`: a cursor is a string, whatever it looks like. Left out, it is null.
            argv += ["-f", f"after={after}"]
        argv += ["-f", f"query={query}"]
        payload = _object(self._json(argv, what="gh api graphql"), "GraphQL reply")
        if payload.get("errors"):
            raise GitHubError(f"gh api graphql returned errors: {payload['errors']}")
        return _object(payload.get("data"), "GraphQL reply data")

    def _pages(
        self, query: str, *, path: tuple[str, ...], **variables: str | int
    ) -> Iterator[tuple[Mapping[str, object], list[object]]]:
        """Each page of the connection at `path` under `data`, as the object holding it
        and its nodes. It ends or raises, so reading to the end is reading every page."""
        *parents, name = path
        after: str | None = None
        used: set[str] = set()
        while True:
            holder = self._graphql(query, after=after, **variables)
            for key in parents:
                holder = _object(holder.get(key), key)
            connection = _object(holder.get(name), name)
            yield holder, _list(connection.get("nodes"), name)
            page = _object(connection.get("pageInfo"), f"{name} page")
            if page.get("hasNextPage") is False:
                return
            after = _str(page.get("endCursor"))
            # A cursor seen before would read the same pages for ever.
            if page.get("hasNextPage") is not True or not after or after in used:
                raise GitHubError(f"cannot follow to the next page of {name}")
            used.add(after)

    def api_user(self) -> str:
        login = self._gh(
            ["gh", "api", "user", "--jq", ".login"], what="gh auth"
        ).strip()
        if not login:
            raise GitHubError("gh auth returned empty login")
        return login

    def open_prs(self, *, owner: str, repo: str) -> tuple[PullRequest, ...]:
        nodes = _list(
            self._json(
                [
                    "gh",
                    "pr",
                    "list",
                    "--repo",
                    f"{owner}/{repo}",
                    "--state",
                    "open",
                    "--limit",
                    str(OPEN_PRS_LIMIT),
                    "--json",
                    _PR_FIELDS,
                ],
                what="gh pr list",
            ),
            "gh pr list",
        )
        _warn_if_full(len(nodes), OPEN_PRS_LIMIT, "open PRs", f"{owner}/{repo}")
        prs = (_pull_request(node) for node in nodes)
        return tuple(pr for pr in prs if pr is not None)

    def prs_with_failed_ci(self, *, owner: str, repo: str) -> tuple[PullRequest, ...]:
        data = self._graphql(_FAILED_CI_QUERY, owner=owner, repo=repo)
        repository = _object(data.get("repository"), "repository")
        nodes = _nodes(repository.get("pullRequests"), "pullRequests")
        _warn_if_full(len(nodes), OPEN_PRS_LIMIT, "failed-CI PRs", f"{owner}/{repo}")
        failed: list[PullRequest] = []
        for node in nodes:
            if not isinstance(node, dict) or not _rollup_failed(
                node.get("statusCheckRollup")
            ):
                continue
            pr = _pull_request(node)
            if pr is not None:
                failed.append(pr)
        return tuple(failed)

    def open_issues(self, *, owner: str, repo: str) -> tuple[Issue, ...]:
        pages = self._pages(
            _OPEN_ISSUES_QUERY,
            path=("repository", "issues"),
            owner=owner,
            repo=repo,
        )
        return tuple(_issue(node) for _, nodes in pages for node in nodes)

    def _pr_view(
        self, *, owner: str, repo: str, number: int, fields: str
    ) -> tuple[PullRequest, Mapping[str, object]]:
        """The PR, and the reply it was read from."""
        what = f"gh pr view {number}"
        view = _object(
            self._json(
                [
                    "gh",
                    "pr",
                    "view",
                    str(number),
                    "--repo",
                    f"{owner}/{repo}",
                    "--json",
                    fields,
                ],
                what=what,
            ),
            what,
        )
        pr = _pull_request(view)
        if pr is None:
            raise GitHubError(f"{what} returned no PR")
        return pr, view

    def pull_request_without_checks(
        self, *, owner: str, repo: str, number: int
    ) -> PullRequest:
        pr, _ = self._pr_view(owner=owner, repo=repo, number=number, fields=_PR_FIELDS)
        return pr

    def pull_request(self, *, owner: str, repo: str, number: int) -> PullRequestDetail:
        what = f"gh pr view {number}"
        pr, view = self._pr_view(
            owner=owner,
            repo=repo,
            number=number,
            fields=f"{_PR_FIELDS},state,statusCheckRollup",
        )
        checks = _list(view.get("statusCheckRollup"), f"{what}: statusCheckRollup")
        return PullRequestDetail(
            number=pr.number,
            url=pr.url,
            title=pr.title,
            head_ref=pr.head_ref,
            head_sha=pr.head_sha,
            author=pr.author,
            author_is_bot=pr.author_is_bot,
            is_draft=pr.is_draft,
            in_this_repo=pr.in_this_repo,
            labels=pr.labels,
            state=_str(view.get("state")) or "",
            checks=tuple(_check(c) for c in checks),
        )

    def commit_checks(self, *, owner: str, repo: str, sha: str) -> tuple[Check, ...]:
        """The REST check-runs endpoint answers ``{"total_count": N, "check_runs": [...]}``
        in lowercase (``status: "completed"``, ``conclusion: "success"``), which is why
        outcomes are case-normalised (spec 20260929T050000Z finding F5). One page only, and
        a commit with more runs than it holds is not answered."""
        what = "gh api check-runs"
        payload = _object(
            self._json(
                [
                    "gh",
                    "api",
                    f"repos/{owner}/{repo}/commits/{sha}/check-runs?per_page="
                    + str(_CHECK_RUNS_LIMIT),
                ],
                what=what,
            ),
            what,
        )
        runs = _list(payload.get("check_runs"), what)
        total = _int(payload.get("total_count"))
        if total is None or total > len(runs):
            raise GitHubError(f"{what} listed {len(runs)} of {total} check runs")
        return tuple(_check(run) for run in runs)

    def review_feedback(self, *, owner: str, repo: str, number: int) -> ReviewFeedback:
        threads: list[ReviewThread] = []
        summaries: list[object] | None = None
        for pull_request, nodes in self._pages(
            _REVIEW_FEEDBACK_QUERY,
            path=("repository", "pullRequest", "reviewThreads"),
            owner=owner,
            repo=repo,
            number=number,
        ):
            threads.extend(_thread(node) for node in nodes)
            if summaries is None:
                summaries = _nodes(pull_request.get("reviews"), "reviews")
                _warn_if_full(
                    len(summaries),
                    _REVIEW_SUMMARIES_LIMIT,
                    "review summaries",
                    f"{owner}/{repo}#{number}",
                )
        return ReviewFeedback(
            threads=tuple(threads),
            summaries=tuple(
                ReviewSummary(
                    comment=_comment(node, stamp="submittedAt"),
                    state=_str(node.get("state")),
                )
                for node in (_object(s, "review") for s in summaries or [])
            ),
        )

    def comments(self, *, owner: str, repo: str, number: int) -> tuple[Comment, ...]:
        what = f"gh pr view {number}"
        view = _object(
            self._json(
                [
                    "gh",
                    "pr",
                    "view",
                    str(number),
                    "--repo",
                    f"{owner}/{repo}",
                    "--json",
                    "comments,reviews",
                ],
                what=what,
            ),
            what,
        )
        entries = (
            (_object(node, what), stamp)
            for surface, stamp in (
                ("reviews", "submittedAt"),
                ("comments", "createdAt"),
            )
            for node in _list(view.get(surface), f"{what}: {surface}")
        )
        return tuple(
            _comment(node, stamp=stamp)
            for node, stamp in entries
            if _str(node.get("body"))
        )

    def inline_comments(
        self, *, owner: str, repo: str, number: int
    ) -> tuple[Comment, ...]:
        """`--paginate --slurp` so a PR with more than one page of inline comments comes
        back as one JSON array of per-page arrays."""
        what = f"gh api pulls/{number}/comments"
        pages = _list(
            self._json(
                [
                    "gh",
                    "api",
                    "--paginate",
                    "--slurp",
                    f"repos/{owner}/{repo}/pulls/{number}/comments",
                ],
                what=what,
            ),
            what,
        )
        found: list[Comment] = []
        for page in pages:
            for node in _list(page, what):
                entry = _object(node, what)
                user = entry.get("user")
                login = user.get("login") if isinstance(user, dict) else None
                body = _str(entry.get("body"))
                if body is None:
                    continue
                found.append(
                    Comment(
                        text=AuthoredText(_str(login), body),
                        created_at=_timestamp(entry.get("created_at")),
                        url=_str(entry.get("html_url")) or "",
                        database_id=_int(entry.get("id")),
                    )
                )
        return tuple(found)

    def issue_activity(self, *, owner: str, repo: str, number: int) -> IssueActivity:
        data = self._graphql(
            _ISSUE_ACTIVITY_QUERY, owner=owner, repo=repo, number=number
        )
        repository = _object(data.get("repository"), "repository")
        issue = _object(repository.get("issue"), f"issue #{number}")
        comments = tuple(
            _comment(_object(node, "issue comment"), stamp="createdAt")
            for node in _nodes(issue.get("comments"), "issue comments")
        )
        linked: list[datetime] = []
        for node in _nodes(issue.get("timelineItems"), "issue timeline"):
            event = _object(node, "timeline event")
            kind = event.get("__typename")
            source = event.get(
                "source" if kind == "CrossReferencedEvent" else "subject"
            )
            when = _timestamp(event.get("createdAt"))
            if (
                kind in ("CrossReferencedEvent", "ConnectedEvent")
                and isinstance(source, dict)
                and source.get("__typename") == "PullRequest"
                and when is not None
            ):
                linked.append(when)
        return IssueActivity(comments=comments, pr_linked_at=tuple(linked))

    def search_prs(
        self, modes: Sequence[ReviewSelectMode], limit: int = REVIEW_SEARCH_MAX_RESULTS
    ) -> ReviewSearch:
        if not 1 <= limit <= REVIEW_SEARCH_MAX_RESULTS:
            raise ValueError(
                f"search_prs limit must be between 1 and {REVIEW_SEARCH_MAX_RESULTS} "
                f"(got {limit})"
            )
        aliases = [m for m in modes if m in REVIEW_SEARCH_QUALIFIERS]
        if not aliases:
            return ReviewSearch(prs=())
        var_decls = ", ".join(f"${m}: String!" for m in aliases)
        selections = "\n".join(
            f"{m}: search(query: ${m}, type: ISSUE, first: {limit}) "
            "{ nodes { ... on PullRequest { " + _REVIEW_NODE_FIELDS + " } } }"
            for m in aliases
        )
        data = self._graphql(
            f"query({var_decls}) {{ {selections} }}",
            **{m: REVIEW_SEARCH_QUALIFIERS[m] for m in aliases},
        )
        prs: list[ReviewPR] = []
        truncated: list[ReviewSelectMode] = []
        for mode in aliases:
            nodes = _nodes(data.get(mode), f"search {mode}")
            if len(nodes) >= limit:
                truncated.append(mode)
            found = (_review_pr(node, mode) for node in nodes)
            prs.extend(pr for pr in found if pr is not None)
        return ReviewSearch(prs=tuple(prs), truncated_modes=tuple(truncated))

    def repo_info(self, *, owner: str, repo: str) -> RepositoryInfo:
        what = f"gh api repos/{owner}/{repo}"
        payload = _object(
            self._json(["gh", "api", f"repos/{owner}/{repo}"], what=what), what
        )
        return RepositoryInfo(
            clone_url=_str(payload.get("clone_url")),
            default_branch=_str(payload.get("default_branch")),
        )

    def pr_create(
        self, *, owner: str, repo: str, branch: str, title: str, body: str
    ) -> int:
        """`gh pr create` and parse the PR number back out of the URL gh prints.

        `gh pr create` has no machine-readable output mode; it prints the new PR's
        URL on stdout, so the number is read from that rather than predicted (the same
        "never invent an id" rule `herdr.py` follows for every id it hands back)."""
        stdout = self._gh(
            [
                "gh",
                "pr",
                "create",
                "--repo",
                f"{owner}/{repo}",
                "--base",
                DEFAULT_PR_BASE,
                "--head",
                branch,
                "--title",
                title,
                "--body",
                body,
            ],
            what="gh pr create",
        )
        match = re.search(r"/pull/(\d+)", stdout)
        if match is None:
            raise GitHubError(f"gh pr create printed no PR url: {stdout.strip()!r}")
        return int(match.group(1))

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
        """The payload goes in as JSON on stdin (``--input -``): inline comments are a
        list of objects, which ``-f``/``-F`` fields cannot express."""
        payload = {
            "commit_id": commit_id,
            "body": body,
            "event": "COMMENT",
            "comments": list(comments),
        }
        exit_code, _stdout, stderr = self._run(
            [
                "gh",
                "api",
                f"repos/{owner}/{repo}/pulls/{number}/reviews",
                "--method",
                "POST",
                "--input",
                "-",
            ],
            stdin=json.dumps(payload),
        )
        if exit_code != 0:
            error = ReviewRejectedError if _GH_HTTP_422 in stderr else GitHubError
            raise error(f"gh api pulls/{number}/reviews failed: {stderr.strip()}")

    def pr_add_label(self, *, owner: str, repo: str, number: int, label: str) -> None:
        self._edit_label(
            "--add-label", owner=owner, repo=repo, number=number, label=label
        )

    def pr_remove_label(
        self, *, owner: str, repo: str, number: int, label: str
    ) -> None:
        self._edit_label(
            "--remove-label", owner=owner, repo=repo, number=number, label=label
        )

    def _edit_label(
        self, flag: str, *, owner: str, repo: str, number: int, label: str
    ) -> None:
        self._gh(
            ["gh", "pr", "edit", str(number), "--repo", f"{owner}/{repo}", flag, label],
            what=f"gh pr edit {number}",
        )


def repo_owner_and_name(remote_url: str) -> tuple[str, str]:
    """Parse owner/repo from a git remote URL. Handles https and ssh forms."""
    url = remote_url.strip()
    url = url.removesuffix(".git").rstrip("/")

    if url.startswith("git@"):
        path = url.split(":", 1)[-1]
    elif "://" in url:
        path = url.split("://", 1)[-1]
        if "/" in path:
            path = path.split("/", 1)[1]
    else:
        path = url

    parts = path.split("/")
    if len(parts) >= 2:
        return parts[-2], parts[-1]
    raise ValueError(f"cannot parse owner/repo from: {remote_url}")


# ---------------------------------------------------------------------------
# Reading `gh` replies. A wrong shape raises `GitHubError`.
# ---------------------------------------------------------------------------


def _object(value: object, what: str) -> Mapping[str, object]:
    if not isinstance(value, dict):
        raise GitHubError(f"{what}: expected an object")
    return value


def _list(value: object, what: str) -> list[object]:
    if not isinstance(value, list):
        raise GitHubError(f"{what}: expected a list")
    return value


def _nodes(connection: object, what: str) -> list[object]:
    """The ``nodes`` list of a GraphQL connection."""
    return _list(_object(connection, what).get("nodes"), what)


def _str(value: object) -> str | None:
    """A non-empty string, else None."""
    return value if isinstance(value, str) and value else None


def _int(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _warn_if_full(count: int, limit: int, what: str, where: str) -> None:
    if count >= limit:
        log.warning(
            "%s: the list of %s stops at %d, there may be more", where, what, limit
        )


def _timestamp(value: object) -> datetime | None:
    """A GitHub ISO-8601 timestamp (``2026-10-24T01:04:56Z``), or None when absent or
    unparseable. GitHub always sends a zone; one without is read as UTC."""
    if not isinstance(value, str):
        return None
    try:
        stamp = datetime.fromisoformat(value)
    except ValueError:
        return None
    return stamp if stamp.tzinfo is not None else stamp.replace(tzinfo=UTC)


def _in_this_repo(node: Mapping[str, object]) -> bool:
    """Only an explicit ``isCrossRepository: false`` counts, so a fork's PR, and a reply
    that does not say, never pass for this repository's."""
    return node.get("isCrossRepository") is False


def _login(node: Mapping[str, object]) -> str | None:
    """``node["author"]["login"]``. None for a deleted account, which GitHub sends as
    ``author: null``."""
    author = node.get("author")
    return _str(author.get("login")) if isinstance(author, dict) else None


_BOT_LOGIN_MARKERS = ("dependabot", "github-actions", "copilot")
_BOT_LOGIN_SUFFIX = "[bot]"
# `gh` shows a GitHub App's login as `app/<name>` (e.g. `app/dependabot`).
_APP_LOGIN_PREFIX = "app/"


def _is_bot(node: Mapping[str, object]) -> bool:
    """A bot author by gh's flag, by the GraphQL type, or by login. A deleted account has
    no login and is not a bot."""
    author = node.get("author")
    if not isinstance(author, dict):
        return False
    if author.get("is_bot") is True or author.get("__typename") == "Bot":
        return True
    login = (_str(author.get("login")) or "").casefold()
    return (
        login.startswith(_APP_LOGIN_PREFIX)
        or login.endswith(_BOT_LOGIN_SUFFIX)
        or any(marker in login for marker in _BOT_LOGIN_MARKERS)
    )


def _labels(value: object) -> tuple[str, ...] | None:
    """Label names from ``[{"name": ...}]`` or the GraphQL ``{"nodes": [...]}``. None
    when any of it cannot be read."""
    if isinstance(value, dict):
        value = value.get("nodes")
    if not isinstance(value, list):
        return None
    names: list[str] = []
    for entry in value:
        name = entry.get("name") if isinstance(entry, dict) else None
        if not isinstance(name, str):
            return None
        names.append(name)
    return tuple(names)


def _pull_request(node: object) -> PullRequest | None:
    """One PR of a `gh pr list`/`view` or GraphQL reply, or None for a node without a
    number."""
    if not isinstance(node, dict):
        return None
    number = _int(node.get("number"))
    if number is None:
        return None
    login = _login(node)
    return PullRequest(
        number=number,
        url=_str(node.get("url")) or "",
        title=AuthoredText(login, _str(node.get("title")) or ""),
        head_ref=_str(node.get("headRefName")) or "",
        head_sha=_str(node.get("headRefOid")),
        author=login,
        author_is_bot=_is_bot(node),
        is_draft=node.get("isDraft") is True,
        in_this_repo=_in_this_repo(node),
        labels=_labels(node.get("labels")),
    )


def _issue(value: object) -> Issue:
    node = _object(value, "issue")
    number = _int(node.get("number"))
    if number is None:
        raise GitHubError("an open issue has no number")
    login = _login(node)
    return Issue(
        number=number,
        title=AuthoredText(login, _str(node.get("title")) or ""),
        author=login,
        labels=_labels(node.get("labels")),
    )


def _review_pr(node: object, mode: ReviewSelectMode) -> ReviewPR | None:
    """Best-effort parse of one search node; a malformed node is skipped, not fatal."""
    if not isinstance(node, dict):
        return None
    number = _int(node.get("number"))
    repository = node.get("repository")
    repo = (
        _str(repository.get("nameWithOwner")) if isinstance(repository, dict) else None
    )
    head_ref = _str(node.get("headRefName"))
    # GraphQL marks these non-null; a node missing one is malformed and unreviewable.
    if number is None or repo is None or head_ref is None:
        return None
    login = _login(node)
    return ReviewPR(
        number=number,
        title=AuthoredText(login, _str(node.get("title")) or ""),
        url=_str(node.get("url")) or "",
        created_at=_str(node.get("createdAt")) or "",
        updated_at=_str(node.get("updatedAt")) or "",
        head_ref=head_ref,
        author=login,
        repo=repo,
        in_this_repo=_in_this_repo(node),
        mode=mode,
    )


def _comment(node: Mapping[str, object], *, stamp: str) -> Comment:
    body = node.get("body")
    return Comment(
        text=AuthoredText(_login(node), body if isinstance(body, str) else ""),
        created_at=_timestamp(node.get(stamp)),
        url=_str(node.get("url")) or "",
        database_id=_int(node.get("databaseId")),
    )


def _thread(value: object) -> ReviewThread:
    node = _object(value, "review thread")
    resolved = node.get("isResolved")
    if not isinstance(resolved, bool):
        raise GitHubError("a review thread does not say whether it is resolved")
    connection = _object(node.get("comments"), "thread comments")
    comments = tuple(
        _comment(_object(c, "thread comment"), stamp="createdAt")
        for c in _list(connection.get("nodes"), "thread comments")
    )
    total = _int(connection.get("totalCount"))
    if total is None:
        raise GitHubError("a review thread does not say how many comments it has")
    # A thread without a root has no author, so nobody trusts it.
    root = comments[0] if comments else Comment(AuthoredText(None, ""), None, "", None)
    return ReviewThread(
        id=_str(node.get("id")) or "",
        is_resolved=resolved,
        is_outdated=node.get("isOutdated") is True,
        path=_str(node.get("path")),
        line=_int(node.get("line")),
        root=root,
        replies=comments[1:],
        comment_count=total,
    )


def _token(value: object) -> str:
    """Uppercase, trimmed copy of one API token, "" when absent. The REST check-runs API
    speaks lowercase (`"completed"`) and the GraphQL rollup uppercase (`"COMPLETED"`)."""
    return "" if value is None else str(value).strip().upper()


def _check_outcome(check: Mapping[str, object]) -> str | None:
    """The outcome of one check, or None while it is still running.

    GitHub reports two shapes: an Actions check has a `status` and, once that is
    COMPLETED, a `conclusion`; a commit status has only a `state`. A finished check that
    names no outcome is "UNKNOWN", which no caller may read as still running."""
    status = check.get("status")
    if status is not None and _token(status) != "COMPLETED":
        return None
    outcome = _token(check.get("conclusion")) or _token(check.get("state"))
    if outcome in ("PENDING", "EXPECTED"):
        return None
    return outcome or "UNKNOWN"


# A check's name and URL are whatever the app that reported it chose, and both land in
# agent prompts: the name is cut to one short line, and only a link to an Actions run
# (which `gh run view` reads) is passed on.
_CHECK_NAME_MAX_CHARS = 100
_ACTIONS_RUN_URL_RE = re.compile(
    r"https://github\.com/[\w.-]+/[\w.-]+/actions/runs/\d+(/job/\d+)?"
)


def _check(value: object) -> Check:
    node = _object(value, "check")
    raw = str(node.get("name") or node.get("context") or "")
    printable = "".join(c if c.isprintable() else " " for c in raw)
    url = str(node.get("detailsUrl") or "")
    return Check(
        name=" ".join(printable.split())[:_CHECK_NAME_MAX_CHARS] or "unknown",
        outcome=_check_outcome(node),
        url=url if _ACTIONS_RUN_URL_RE.fullmatch(url) else "",
    )


def _rollup_failed(rollup: object) -> bool:
    """Whether a PR's `statusCheckRollup` holds a failed check. None is a PR without
    checks."""
    if rollup is None:
        return False
    node = _object(rollup, "statusCheckRollup")
    contexts = _object(node.get("contexts"), "check contexts")
    listed = _list(contexts.get("nodes"), "check contexts")
    if any(_check(c).failed for c in listed):
        return True
    page = _object(contexts.get("pageInfo"), "check contexts page")
    return (
        page.get("hasNextPage") is not False and node.get("state") in FAILING_CI_STATES
    )


# -- reads made from a checkout ---------------------------------------------------------


@dataclass(frozen=True, slots=True)
class OwnPR:
    """One open PR the authenticated account opened from a branch of the checkout's
    repository. Title and body are plain strings: the listing is limited to
    ``--author @me``, so the question of whose text to accept is already answered."""

    head_ref: str
    title: str
    body: str


@dataclass(frozen=True, slots=True)
class MergedPr:
    """One merged PR. A None `head_oid` or `merged_at` is one GitHub did not give."""

    head_oid: str | None
    merged_at: str | None


def _list_in_checkout(checkout: Path, argv: list[str], *, what: str) -> list[object]:
    stdout = _output(_run_gh(argv, timeout_s=_TIMEOUT_S, cwd=checkout), what)
    return _list(_decoded(stdout, what), what)


def own_open_prs(checkout: Path) -> tuple[OwnPR, ...]:
    """The open PRs this account opened in the checkout's repository. Anyone can open a
    PR that names an issue, so another author's and a fork's are never returned."""
    entries = _list_in_checkout(
        checkout,
        [
            "gh",
            "pr",
            "list",
            "--state",
            "open",
            "--author",
            "@me",
            "--json",
            "headRefName,number,title,body,isCrossRepository",
        ],
        what="gh pr list",
    )
    _warn_if_full(len(entries), _OWN_PRS_LIMIT, "own open PRs", str(checkout))
    return tuple(
        OwnPR(
            head_ref=_str(entry.get("headRefName")) or "",
            title=_str(entry.get("title")) or "",
            body=_str(entry.get("body")) or "",
        )
        for entry in entries
        if isinstance(entry, dict) and _in_this_repo(entry)
    )


def open_pr_paths(checkout: Path) -> frozenset[str]:
    """Every path changed by an open PR from a branch of the checkout's repository, by
    any author, up to the 3,000 files of one PR that GitHub lists."""
    entries = _list_in_checkout(
        checkout,
        [
            "gh",
            "pr",
            "list",
            "--state",
            "open",
            "--limit",
            str(_OPEN_PR_PATHS_LIMIT),
            "--json",
            "number,headRefName,files,changedFiles,isCrossRepository",
        ],
        what="gh pr list",
    )
    _warn_if_full(len(entries), _OPEN_PR_PATHS_LIMIT, "open PRs", str(checkout))
    paths: set[str] = set()
    for entry in entries:
        if not isinstance(entry, dict) or not _in_this_repo(entry):
            continue
        files = entry.get("files")
        listed = files if isinstance(files, list) else []
        total = entry.get("changedFiles")
        # `gh pr list` returns a PR's first 100 files and says nothing about the rest.
        if isinstance(total, int) and total > len(listed):
            paths.update(_pr_paths(checkout, entry.get("number")))
            continue
        for changed in listed:
            path = changed.get("path") if isinstance(changed, dict) else None
            if isinstance(path, str):
                paths.add(path)
    return frozenset(paths)


def _pr_paths(checkout: Path, number: object) -> list[str]:
    """Every path one PR changes, up to GitHub's 3,000, read page by page. `gh` fills
    `{owner}` and `{repo}` in from the checkout."""
    if not isinstance(number, int):
        raise GitHubError("gh pr list: a PR with a cut file list has no number")
    argv = [
        "gh",
        "api",
        "--paginate",
        f"repos/{{owner}}/{{repo}}/pulls/{number}/files?per_page=100",
        "--jq",
        ".[].filename",
    ]
    result = _run_gh(argv, timeout_s=_TIMEOUT_S, cwd=checkout)
    return _output(result, f"gh api files of PR #{number}").splitlines()


def merged_prs(checkout: Path) -> dict[str, list[MergedPr]]:
    """Head branch name -> every merged PR that used it. A name is not an identity: it
    can be reused, or shared with a fork's PR, so the caller matches on the commit."""
    what = "gh pr list --state merged"
    entries = _list_in_checkout(
        checkout,
        [
            "gh",
            "pr",
            "list",
            "--state",
            "merged",
            "--limit",
            str(_MERGED_PRS_LIMIT),
            "--json",
            "headRefName,headRefOid,mergedAt",
        ],
        what=what,
    )
    _warn_if_full(len(entries), _MERGED_PRS_LIMIT, "merged PRs", str(checkout))
    found: dict[str, list[MergedPr]] = {}
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        head_ref = entry.get("headRefName")
        if isinstance(head_ref, str):
            found.setdefault(head_ref, []).append(
                MergedPr(_str(entry.get("headRefOid")), _str(entry.get("mergedAt")))
            )
    return found


def has_open_pr(checkout: Path, branch: str) -> bool:
    """Whether `branch` has an open PR in the checkout's repository. `--head` matches on
    the branch name alone, so a fork's PR is listed too and does not count."""
    entries = _list_in_checkout(
        checkout,
        [
            "gh",
            "pr",
            "list",
            "--head",
            branch,
            "--state",
            "open",
            "--json",
            "isCrossRepository",
        ],
        what=f"gh pr list for {branch}",
    )
    return any(isinstance(e, Mapping) and _in_this_repo(e) for e in entries)
