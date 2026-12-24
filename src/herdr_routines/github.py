"""Facts read from GitHub: the `gh` client and the readers of its payloads.

A leaf module (it imports no sibling), so any module can depend on it.
"""

import json
import logging
import re
import subprocess
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Literal, Protocol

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


class GhClient(Protocol):
    """Abstracts gh CLI calls for testability."""

    def api_user(self) -> str:
        """Return the authenticated user's login."""
        ...

    def pr_list(
        self, *, owner: str, repo: str, state: str, limit: int
    ) -> list[dict[str, object]]:
        """Return open PRs with number, headRefName, author, url, labels (labels are
        what a `github_event` `prs:labels` poll matches on), isCrossRepository (a
        fork PR is never auto-fixed, see `list_open_prs`) and isDraft / author.is_bot
        (what the `oldest_unreviewed_pr` selector filters on; absent reads as false).
        Raises ``RuntimeError`` when gh fails or answers with something that is not a
        PR list — "could not list" must never read as "no open PRs"."""
        ...

    def pr_view(self, *, owner: str, repo: str, number: int) -> dict[str, object]:
        """Return PR details including statusCheckRollup."""
        ...

    def graphql(self, query: str, **variables: str) -> dict[str, object]:
        """Execute a GraphQL query via gh api graphql."""
        ...

    def commit_check_runs(
        self, *, owner: str, repo: str, sha: str
    ) -> list[dict[str, object]]:
        """Return the check runs reported for one commit (REST shape: lowercase
        ``status``/``conclusion``). Raises ``RuntimeError`` when the query fails —
        callers must treat that as "unverifiable", not as "green"."""
        ...

    def pr_review_comments(
        self, *, owner: str, repo: str, number: int
    ) -> list[dict[str, object]]:
        """Every inline review comment on the PR (REST ``pulls/{n}/comments``). Raises
        ``RuntimeError`` when the query fails. Gate 6 needs this because the
        ``code-review`` skill puts its ``[blocking]`` tags on inline comments, which
        ``gh pr view --json comments,reviews`` never returns."""
        ...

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
        posted, and plain ``RuntimeError`` on any other failure, where the review may have
        landed (a timeout)."""
        ...

    def pr_add_label(self, *, owner: str, repo: str, number: int, label: str) -> None:
        """Add one existing label to the PR. Raises ``RuntimeError`` on any failure,
        including a label the repo does not have."""
        ...

    def pr_remove_label(
        self, *, owner: str, repo: str, number: int, label: str
    ) -> None:
        """Remove one label from the PR. Raises ``RuntimeError`` on any failure."""
        ...

    def pr_create(
        self, *, owner: str, repo: str, branch: str, title: str, body: str
    ) -> int:
        """Open a PR from ``branch`` and return its number. Raises ``RuntimeError`` on
        any failure — stage 5 of the pipeline (issue 056 phase C) turns that into a
        gate-5 failure hours later, so it must never be a silent no-op."""
        ...

    def search_prs(
        self, modes: Sequence[ReviewSelectMode], limit: int = REVIEW_SEARCH_MAX_RESULTS
    ) -> ReviewSearch | None:
        """One batched ``gh api graphql`` search, one alias per selected mode. Returns
        ``None`` on any failure (fail closed — an unknown answer must never mean
        "nothing to review"). Raises ``ValueError`` for a ``limit`` below 1 or above
        ``REVIEW_SEARCH_MAX_RESULTS``."""
        ...

    def pr_review_bodies(
        self, *, owner: str, repo: str, number: int
    ) -> list[PostedBody] | None:
        """The PR's posted review bodies **and** issue comments, concatenated (one
        ``gh pr view --json comments,reviews`` call), each with its author so callers
        can count only what a trusted author posted, and when it was posted. Returns ``None`` on any failure;
        every caller treats ``None`` as *unverified*, never as "empty"."""
        ...

    def repo_info(self, *, owner: str, repo: str) -> dict[str, object] | None:
        """``gh api repos/{owner}/{repo}`` → a mapping carrying at least ``clone_url``
        and ``default_branch``. ``None`` on any failure."""
        ...


@dataclass(frozen=True, slots=True)
class ReviewPR:
    """One open PR returned by a review search, before skip/guard filtering."""

    number: int
    title: str
    url: str
    created_at: str
    updated_at: str
    head_ref: str
    author: str | None  # None for a deleted ("ghost") author
    repo: str  # base repo "owner/name" (repository.nameWithOwner)
    head_repo: str | None  # head repo "owner/name", or None when unknown
    mode: ReviewSelectMode  # the selected mode alias that returned it


@dataclass(frozen=True, slots=True)
class ReviewSearch:
    """The batched search result: nodes plus the modes that hit the search ``limit``
    (recorded as ``truncated_modes`` — phase A does not paginate)."""

    prs: tuple[ReviewPR, ...]
    truncated_modes: tuple[ReviewSelectMode, ...] = ()


@dataclass(frozen=True, slots=True)
class PostedBody:
    """One review or comment body posted on a PR, with its author's login (None for a
    deleted account). The author is what decides whether the body counts: anyone can
    write any text on a public PR."""

    author: str | None
    body: str
    # When the body was posted: a review's `submittedAt` or a comment's `createdAt`. None
    # when GitHub gave none (a pending review) or it did not parse, which the post-run
    # `review_posted` gate treats as "not fresh" (issue 071).
    created_at: datetime | None = None


class ReviewRejectedError(RuntimeError):
    """GitHub refused the review payload (HTTP 422): nothing was posted."""


# `gh api` prints an HTTP failure to stderr as `gh: <message> (HTTP <status>)`.
_GH_HTTP_422 = "(HTTP 422)"


class RealGhClient:
    """Subprocess-based gh CLI implementation."""

    def __init__(self, *, timeout_s: float = 30) -> None:
        self._timeout_s = timeout_s

    def _run(
        self, argv: list[str], *, stdin: str | None = None
    ) -> tuple[int, str, str]:
        try:
            proc = subprocess.run(
                argv,
                input=stdin,
                capture_output=True,
                text=True,
                timeout=self._timeout_s,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return 124, "", "gh timed out"
        return proc.returncode, proc.stdout, proc.stderr

    def api_user(self) -> str:
        exit_code, stdout, stderr = self._run(["gh", "api", "user", "--jq", ".login"])
        if exit_code != 0:
            raise RuntimeError(f"gh auth failed: {stderr.strip()}")
        login = stdout.strip()
        if not login:
            raise RuntimeError("gh auth returned empty login")
        return login

    def pr_list(
        self, *, owner: str, repo: str, state: str, limit: int
    ) -> list[dict[str, object]]:
        exit_code, stdout, stderr = self._run(
            [
                "gh",
                "pr",
                "list",
                "--repo",
                f"{owner}/{repo}",
                "--state",
                state,
                "--limit",
                str(limit),
                "--json",
                "number,headRefName,headRefOid,author,url,labels,isCrossRepository,isDraft",
            ]
        )
        if exit_code != 0:
            raise RuntimeError(f"gh pr list failed: {stderr.strip()}")
        try:
            payload = json.loads(stdout)
        except json.JSONDecodeError as e:
            raise RuntimeError(f"gh pr list returned undecodable JSON: {e}") from e
        if not isinstance(payload, list):
            # RuntimeError like every other "gh could not answer" (callers catch that).
            raise RuntimeError("gh pr list returned a non-list payload")  # noqa: TRY004
        return [p for p in payload if isinstance(p, dict)]

    def pr_view(self, *, owner: str, repo: str, number: int) -> dict[str, object]:
        exit_code, stdout, stderr = self._run(
            [
                "gh",
                "pr",
                "view",
                str(number),
                "--repo",
                f"{owner}/{repo}",
                # `state`/`url` for stage 5's gate 5 (issue 056 phase C), which has to
                # confirm the PR it just opened is the live one on the right head;
                # `comments`/`reviews` for gate 6's tier-label check, `headRefOid` for
                # issue 070's "did the fix worker move the head", `labels` for the review
                # publisher's `pending-review` removal (issue 102). All are additive:
                # `statusCheckRollup` is still there for the CI gate.
                "--json",
                "statusCheckRollup,headRefName,headRefOid,state,url,comments,reviews,labels",
            ]
        )
        if exit_code != 0:
            raise RuntimeError(f"gh pr view {number} failed: {stderr.strip()}")
        try:
            payload = json.loads(stdout)
        except json.JSONDecodeError:
            return {}
        return payload if isinstance(payload, dict) else {}

    def pr_review_comments(
        self, *, owner: str, repo: str, number: int
    ) -> list[dict[str, object]]:
        """`--paginate --slurp` so a PR with more than one page of inline comments comes
        back as one JSON array of per-page arrays, which is flattened here."""
        exit_code, stdout, stderr = self._run(
            [
                "gh",
                "api",
                "--paginate",
                "--slurp",
                f"repos/{owner}/{repo}/pulls/{number}/comments",
            ]
        )
        if exit_code != 0:
            raise RuntimeError(
                f"gh api pulls/{number}/comments failed: {stderr.strip()}"
            )
        try:
            pages = json.loads(stdout)
        except json.JSONDecodeError:
            return []
        if not isinstance(pages, list):
            return []
        return [
            c
            for page in pages
            for c in (page if isinstance(page, list) else [])
            if isinstance(c, dict)
        ]

    def pr_create(
        self, *, owner: str, repo: str, branch: str, title: str, body: str
    ) -> int:
        """`gh pr create` and parse the PR number back out of the URL gh prints.

        `gh pr create` has no machine-readable output mode; it prints the new PR's
        URL on stdout, so the number is read from that rather than predicted (the same
        "never invent an id" rule `herdr.py` follows for every id it hands back)."""
        exit_code, stdout, stderr = self._run(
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
            ]
        )
        if exit_code != 0:
            raise RuntimeError(f"gh pr create failed: {stderr.strip()}")
        match = re.search(r"/pull/(\d+)", stdout)
        if match is None:
            raise RuntimeError(f"gh pr create printed no PR url: {stdout.strip()!r}")
        return int(match.group(1))

    def search_prs(
        self, modes: Sequence[ReviewSelectMode], limit: int = REVIEW_SEARCH_MAX_RESULTS
    ) -> ReviewSearch | None:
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
        query = f"query({var_decls}) {{ {selections} }}"
        try:
            data = self.graphql(
                query, **{m: REVIEW_SEARCH_QUALIFIERS[m] for m in aliases}
            )
        except Exception as e:  # noqa: BLE001 — fail closed, never "nothing to do"
            log.warning("review search failed: %s", e)
            return None
        payload = data.get("data")
        if not isinstance(payload, dict):
            return None
        prs: list[ReviewPR] = []
        truncated: list[ReviewSelectMode] = []
        for mode in aliases:
            bucket = payload.get(mode)
            if not isinstance(bucket, dict):
                return None
            nodes = bucket.get("nodes")
            if not isinstance(nodes, list):
                return None
            if len(nodes) >= limit:
                truncated.append(mode)
            for node in nodes:
                pr = _parse_review_node(node, mode)
                if pr is not None:
                    prs.append(pr)
        return ReviewSearch(prs=tuple(prs), truncated_modes=tuple(truncated))

    def pr_review_bodies(
        self, *, owner: str, repo: str, number: int
    ) -> list[PostedBody] | None:
        exit_code, stdout, _stderr = self._run(
            [
                "gh",
                "pr",
                "view",
                str(number),
                "--repo",
                f"{owner}/{repo}",
                "--json",
                "comments,reviews",
            ]
        )
        if exit_code != 0:
            return None
        try:
            payload = json.loads(stdout)
        except json.JSONDecodeError:
            return None
        if not isinstance(payload, dict):
            return None
        bodies: list[PostedBody] = []
        for surface, stamp_key in (
            ("reviews", "submittedAt"),
            ("comments", "createdAt"),
        ):
            items = payload.get(surface, [])
            if not isinstance(items, list):
                continue
            for item in items:
                if not isinstance(item, dict):
                    continue
                body = item.get("body", "")
                if isinstance(body, str) and body:
                    login = _author_login(item)
                    bodies.append(
                        PostedBody(
                            author=login if isinstance(login, str) else None,
                            body=body,
                            created_at=_parse_timestamp(item.get(stamp_key)),
                        )
                    )
        return bodies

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
            error = ReviewRejectedError if _GH_HTTP_422 in stderr else RuntimeError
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
        exit_code, _stdout, stderr = self._run(
            [
                "gh",
                "pr",
                "edit",
                str(number),
                "--repo",
                f"{owner}/{repo}",
                flag,
                label,
            ]
        )
        if exit_code != 0:
            raise RuntimeError(f"gh pr edit {number} failed: {stderr.strip()}")

    def repo_info(self, *, owner: str, repo: str) -> dict[str, object] | None:
        exit_code, stdout, _stderr = self._run(["gh", "api", f"repos/{owner}/{repo}"])
        if exit_code != 0:
            return None
        try:
            payload = json.loads(stdout)
        except json.JSONDecodeError:
            return None
        return payload if isinstance(payload, dict) else None

    def graphql(self, query: str, **variables: str) -> dict[str, object]:
        argv = ["gh", "api", "graphql"]
        for k, v in variables.items():
            argv += ["-F", f"{k}={v}"]
        argv += ["-f", f"query={query}"]
        exit_code, stdout, stderr = self._run(argv)
        if exit_code != 0:
            raise RuntimeError(f"gh api graphql failed: {stderr.strip()}")
        try:
            payload = json.loads(stdout)
        except json.JSONDecodeError:
            return {}
        return payload if isinstance(payload, dict) else {}

    def commit_check_runs(
        self, *, owner: str, repo: str, sha: str
    ) -> list[dict[str, object]]:
        """The REST check-runs endpoint, whose response is
        ``{"total_count": N, "check_runs": [...]}`` — a dict, not a list, so the
        ``check_runs`` key has to be unwrapped. The entries use the *lowercase* REST
        vocabulary (``status: "completed"``, ``conclusion: "success"``), which is
        why ``check_outcome`` normalises case (spec 20260929T050000Z finding F5)."""
        exit_code, stdout, stderr = self._run(
            ["gh", "api", f"repos/{owner}/{repo}/commits/{sha}/check-runs"]
        )
        if exit_code != 0:
            raise RuntimeError(f"gh api check-runs failed: {stderr.strip()}")
        try:
            payload = json.loads(stdout)
        except json.JSONDecodeError:
            return []
        if not isinstance(payload, dict):
            return []
        raw = payload.get("check_runs", [])
        if not isinstance(raw, list):
            return []
        return [c for c in raw if isinstance(c, dict)]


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


def effective_trusted_authors(
    configured: Iterable[str], *, viewer_login: str
) -> frozenset[str]:
    """The set of GitHub logins whose PRs and review feedback unattended agents act on:
    the configured ``trusted_review_authors`` (``config.DEFAULT_TRUSTED_REVIEW_AUTHORS``
    when unset) plus the authenticated ``gh`` user, who is resolved at runtime rather
    than written into config. Logins are case-insensitive on GitHub, so the set is
    casefolded; compare with `is_trusted_author`, never with ``in`` on a raw login.

    The one place this set is built, so the pr_health auto-fix and the pipeline's
    stage 7 can never disagree about who is trusted."""
    logins = {login.strip().casefold() for login in configured if login.strip()}
    if viewer_login.strip():
        logins.add(viewer_login.strip().casefold())
    return frozenset(logins)


def is_trusted_author(login: object, trusted: frozenset[str]) -> bool:
    """Whether ``login`` (as read from a gh payload) is in the effective trusted set.
    A missing or empty login — a deleted ("ghost") account comes back as ``author:
    null`` — is never trusted."""
    return isinstance(login, str) and bool(login) and login.casefold() in trusted


def _parse_timestamp(value: object) -> datetime | None:
    """A GitHub ISO-8601 timestamp (``2026-10-24T01:04:56Z``), or None when absent or
    unparseable."""
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def _author_login(node: Mapping[str, object]) -> object:
    """``node["author"]["login"]``, or None when either hop is missing."""
    author = node.get("author")
    return author.get("login") if isinstance(author, dict) else None


def is_same_repo_pr(pr: Mapping[str, object]) -> bool:
    """Whether a PR payload says its head branch lives in this repository. Only an
    explicit ``isCrossRepository: false`` counts: a fork PR's branch name is chosen by
    the fork, so it must never be checked out or acted on as if it were one of ours,
    and a payload that does not say is treated as a fork rather than guessed at."""
    return pr.get("isCrossRepository") is False


def _token(value: object) -> str:
    """Uppercase, trimmed copy of one API token, "" when absent. The REST check-runs API
    speaks lowercase (`"completed"`) and the GraphQL rollup uppercase (`"COMPLETED"`)."""
    return "" if value is None else str(value).strip().upper()


def check_outcome(check: Mapping[str, object]) -> str | None:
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


def check_name(check: Mapping[str, object]) -> str:
    raw = str(check.get("name") or check.get("context") or "")
    printable = "".join(c if c.isprintable() else " " for c in raw)
    return " ".join(printable.split())[:_CHECK_NAME_MAX_CHARS] or "unknown"


@dataclass(frozen=True, slots=True)
class FailedCheck:
    name: str
    outcome: str
    url: str  # the Actions run or job, "" for any other check


def failed_checks(checks: object) -> list[FailedCheck]:
    """The failed entries of a `statusCheckRollup`; none when it is not a list."""
    if not isinstance(checks, list):
        return []
    failed: list[FailedCheck] = []
    for check in checks:
        if not isinstance(check, dict):
            continue
        outcome = check_outcome(check)
        if outcome in FAILING_CI_STATES:
            url = str(check.get("detailsUrl") or "")
            if not _ACTIONS_RUN_URL_RE.fullmatch(url):
                url = ""
            failed.append(FailedCheck(check_name(check), outcome, url))
    return failed


_REVIEW_NODE_FIELDS = (
    "number title url createdAt updatedAt headRefName "
    "author { login } repository { nameWithOwner } headRepository { nameWithOwner }"
)


def _parse_review_node(node: object, mode: ReviewSelectMode) -> ReviewPR | None:
    """Best-effort parse of one search node; a malformed node is skipped, not fatal."""
    if not isinstance(node, dict):
        return None
    number = node.get("number")
    if not isinstance(number, int):
        return None
    login = _name_or_none(node.get("author"), "login")
    repo = _name_or_none(node.get("repository"), "nameWithOwner")
    head_ref = str(node.get("headRefName", ""))
    # GraphQL marks both non-null; a node missing either is malformed and unreviewable.
    if repo is None or not head_ref:
        return None
    return ReviewPR(
        number=number,
        title=str(node.get("title", "")),
        url=str(node.get("url", "")),
        created_at=str(node.get("createdAt", "")),
        updated_at=str(node.get("updatedAt", "")),
        head_ref=head_ref,
        author=login,
        repo=repo,
        head_repo=_name_or_none(node.get("headRepository"), "nameWithOwner"),
        mode=mode,
    )


def _name_or_none(block: object, key: str) -> str | None:
    """``block[key]`` when it is a non-empty string, else None (null block, missing
    key, or a non-string value all read as "unknown")."""
    if not isinstance(block, dict):
        return None
    value = block.get(key)
    return value if isinstance(value, str) and value else None


def _label_names(labels: object) -> list[str]:
    """Flatten the label shapes gh returns to bare names. Handles both the REST
    ``[{"name": ...}, ...]`` list and the GraphQL ``{"nodes": [{"name": ...}]}``
    wrapper, plus a bare list of strings."""
    if isinstance(labels, dict):
        labels = labels.get("nodes")
    if not isinstance(labels, list):
        return []
    names: list[str] = []
    for lbl in labels:
        if isinstance(lbl, dict) and isinstance(lbl.get("name"), str):
            names.append(lbl["name"])
        elif isinstance(lbl, str):
            names.append(lbl)
    return names


def _graphql_nodes(data: object, *path: str) -> list[object]:
    """Walk a nested GraphQL response down ``path`` and return the node list, or an
    empty list when any hop is missing/wrong-shaped. Keeps the poll parsers free of
    the repeated isinstance ladder."""
    node: object = data
    for key in path:
        if not isinstance(node, dict):
            return []
        node = node.get(key)
    return node if isinstance(node, list) else []
