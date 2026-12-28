"""Target selectors (issue 073): code decides what a routine run acts on, before any agent.

A job names a selector under `pick:`; `tick._run_routine` (the tick and `herdr-routines run`
both land there) calls `select_target` before dispatch. No target means the run is skipped
(`no_target`), a target reaches the prompt as `$ROUTINE_TARGET`, the history record and the
verify gates. A selector that cannot answer (gh failure, truncated listing, an unreadable
review thread) is `SelectorFailed`, never "no target": an error must not look like an idle
queue.

A multi-target selector (issue 076, `MULTI_TARGET_REGISTRY`) answers with a `Classification`
instead: every PR it looked at with its verdict, and the ordered ones to act on. It goes
through `select_targets`.

Every network call goes through the injected `GhClient`, which bounds each call with a
timeout. The one non-gh call is the local `git remote get-url origin` lookup.
"""

import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Literal

from herdr_routines import verify
from herdr_routines.config import MULTI_TARGET_SELECTORS, Job, TargetSelector
from herdr_routines.gates import remote_owner_and_repo
from herdr_routines.github import (
    OPEN_PRS_LIMIT,
    GhClient,
    GitHubError,
    PullRequest,
    TrustedAuthors,
    repo_owner_and_name,
)
from herdr_routines.repos import is_repo_less
from herdr_routines.review_scan import Classification, classify_review_candidates
from herdr_routines.verify import VerifyTarget

log = logging.getLogger(__name__)

# What code picks is exactly what `review_posted` later checks.
SelectedTarget = VerifyTarget


@dataclass(frozen=True, slots=True)
class SelectorContext:
    job: Job
    gh: GhClient
    trusted_review_authors: tuple[str, ...]
    # The attempt budget of `my_open_prs` reads the job's own history.
    history_path: Path | None = None
    # The dispatch's clock, for the age of a quota wall; None is the current time.
    now: datetime | None = None
    # A run a person asked for tries a target in its daily quota wait too.
    on_demand: bool = False


# The closed set of `reason` values a failed selector run may record.
SelectorFailureReason = Literal["selector_failed", "gh_auth_missing", "search_failed"]


@dataclass(frozen=True, slots=True)
class SelectorFailed:
    error: str
    # The `reason` the run's `failed` record carries.
    reason: SelectorFailureReason = "selector_failed"


class SelectorError(RuntimeError):
    """A selector that cannot answer, with the `reason` its `failed` record should carry
    (`gh_auth_missing` and `search_failed` are the reasons `kind: review` always recorded)."""

    def __init__(self, reason: SelectorFailureReason, message: str) -> None:
        super().__init__(message)
        self.reason: SelectorFailureReason = reason


def _job_owner_and_repo(job: Job) -> tuple[str, str]:
    """`repository:` when the job has one (the selector runs before `ensure_repo`, so a
    managed clone may not exist yet); otherwise the checkout's `origin`."""
    if job.repository:
        return repo_owner_and_name(job.repository)
    return remote_owner_and_repo(job.repo)


def job_own_repo(job: Job) -> str | None:
    """`owner/repo` of the job's own checkout, or None for a repo-less job (`kind: review`,
    whose `repo` is the managed base dir that per-repo checkouts land under). Raises when
    the checkout's `origin` cannot be read."""
    if is_repo_less(job):
        return None
    owner, repo = _job_owner_and_repo(job)
    return f"{owner}/{repo}"


def _skip_label(pr: PullRequest, skip: frozenset[str]) -> str | None:
    """The first label on `pr` that is in `skip`, spelled as the PR spells it, if any.

    GitHub label identity is case-insensitive, so both sides are casefolded; matching is
    by whole name, so `release` never skips `pre-release`. Raises `TypeError` when the
    labels could not be read: that must not read as "not labeled" (issue 101)."""
    if pr.labels is None:
        raise TypeError(f"unreadable labels on #{pr.number}")
    for name in pr.labels:
        if name.casefold() in skip:
            return name
    return None


def oldest_unreviewed_pr(ctx: SelectorContext) -> SelectedTarget | None:
    """The lowest-numbered open, non-draft, non-bot PR from a branch of the job's own repo
    (never a fork's) with no trusted code review on it. Raises when any probe cannot
    answer."""
    owner, repo = _job_owner_and_repo(ctx.job)
    trusted = TrustedAuthors.of(
        ctx.trusted_review_authors, viewer_login=ctx.gh.api_user()
    )
    prs = ctx.gh.open_prs(owner=owner, repo=repo)
    # A listing that fills its page may have more behind it (newest first), so the lowest
    # unreviewed number could be missing: that is a failure, not a pick.
    if len(prs) >= OPEN_PRS_LIMIT:
        raise RuntimeError(
            f"{owner}/{repo} has {len(prs)} open PRs, the listing limit: "
            "the oldest unreviewed one may be missing"
        )
    # No configured labels means the check does not run at all: selection is unchanged.
    skip = frozenset(name.casefold() for name in ctx.job.pick_skip_labels)
    candidates: list[int] = []
    for pr in prs:
        if pr.is_draft or pr.author_is_bot:
            continue
        if not pr.in_this_repo:
            log.info("%s: skipping #%d (from a fork)", ctx.job.name, pr.number)
            continue
        if skip:
            try:
                matched = _skip_label(pr, skip)
            except TypeError as e:
                # Fail closed: an unknown answer must not read as "not skipped" and spend
                # the review the option exists to avoid (issue 101).
                raise RuntimeError(
                    f"could not read the labels of {owner}/{repo}#{pr.number}"
                ) from e
            if matched is not None:
                log.info(
                    "%s: skipping #%d (label %s)", ctx.job.name, pr.number, matched
                )
                continue
        candidates.append(pr.number)
    for number in sorted(candidates):
        try:
            comments = ctx.gh.comments(owner=owner, repo=repo, number=number)
        except GitHubError as e:
            # Unverifiable: guessing "unreviewed" risks a double review, guessing
            # "reviewed" silently skips the PR.
            raise RuntimeError(
                f"could not read the review thread of {owner}/{repo}#{number}: {e}"
            ) from e
        if not any(
            verify.is_trusted_review(
                c, marker=verify.CODE_REVIEW_HEADER, trusted=trusted
            )
            for c in comments
        ):
            return SelectedTarget(owner, repo, number)
    return None


def my_open_prs(ctx: SelectorContext) -> Classification:
    """The open PRs the authenticated user opened and/or was asked to review, in every repo,
    through the review scan's search, skip rules and re-review guards (marker and attempt
    budget), capped to `max_targets_per_run`. Raises `SelectorError` when the answer is
    unknowable: an unknown search result must never read as "nothing to review"."""
    job = ctx.job
    if not job.select:
        raise SelectorError("selector_failed", "my_open_prs needs a 'select' list")
    if ctx.history_path is None:
        raise SelectorError(
            "selector_failed",
            "my_open_prs needs the job's history for its attempt budget",
        )
    try:
        login = ctx.gh.api_user()
    except Exception as e:
        raise SelectorError("gh_auth_missing", str(e)) from e
    classification = classify_review_candidates(
        ctx.gh,
        job,
        login=login,
        history_path=ctx.history_path,
        trusted_authors=TrustedAuthors.of(
            ctx.trusted_review_authors, viewer_login=login
        ),
        now=ctx.now,
        on_demand=ctx.on_demand,
    )
    if classification is None:
        raise SelectorError("search_failed", "the PR search failed")
    return classification


TARGET_SELECTORS: dict[
    TargetSelector, Callable[[SelectorContext], SelectedTarget | None]
] = {
    "oldest_unreviewed_pr": oldest_unreviewed_pr,
}

MULTI_TARGET_REGISTRY: dict[
    TargetSelector, Callable[[SelectorContext], Classification]
] = {
    "my_open_prs": my_open_prs,
}


def select_target(ctx: SelectorContext) -> SelectedTarget | SelectorFailed | None:
    """Run the job's selector: a target, None for "nothing to do", or `SelectorFailed`.
    The one pre-dispatch entry point, so a scheduled tick and a manual run behave alike."""
    pick = ctx.job.pick
    if pick is None:
        return None
    if pick in MULTI_TARGET_SELECTORS:
        return SelectorFailed(f"selector {pick} returns several targets")
    try:
        return TARGET_SELECTORS[pick](ctx)
    except Exception as e:  # noqa: BLE001 — a selector that blows up has not said "nothing to do"
        log.warning("%s: selector %s failed: %s", ctx.job.name, pick, e)
        return SelectorFailed(str(e))


def select_targets(ctx: SelectorContext) -> Classification | SelectorFailed:
    """Run the job's multi-target selector: the `Classification` of what it found, or
    `SelectorFailed`. Same fail-closed rule as `select_target`."""
    pick = ctx.job.pick
    if pick is None or pick not in MULTI_TARGET_REGISTRY:
        return SelectorFailed(f"selector {pick} is not a multi-target selector")
    try:
        return MULTI_TARGET_REGISTRY[pick](ctx)
    except SelectorError as e:
        log.warning("%s: selector %s failed: %s", ctx.job.name, pick, e)
        return SelectorFailed(str(e), reason=e.reason)
    except Exception as e:  # noqa: BLE001 — a selector that blows up has not said "nothing to do"
        log.warning("%s: selector %s failed: %s", ctx.job.name, pick, e)
        return SelectorFailed(str(e))
