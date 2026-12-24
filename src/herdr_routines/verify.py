"""Post-run verify gates (issue 071): what proves a run worked, as a job field.

A routine run is `done` once its agent settles with a non-empty `$ROUTINE_REPORT`, which
is the agent's word and nothing more (fitted #839: a one-line report claimed a review that
was never posted). A job lists gates under `verify:`; `runner.execute_run` runs them after
the agent settles and fails the run on any miss. `kind: review` loads with
`verify: [review_posted]` and a target known to code (issue 076), so its per-target
post-condition is this gate and there is one implementation of it.

Every external call goes through the injected `GhClient` (which bounds each call with a
timeout). A probe that errors or times out is a failed gate, never an exception and never
a pass.
"""

import logging
import re
import subprocess
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Final

from herdr_routines.config import Job, VerifyGate
from herdr_routines.gates import GateVerdict
from herdr_routines.github import Comment, GhClient, TrustedAuthors
from herdr_routines.reasons import Reason, ReasonText

log = logging.getLogger(__name__)

# The header the code-review skill opens its review body with, used as the marker when the
# caller has none (a routine job's agent picks its own target and has no per-target marker).
CODE_REVIEW_HEADER = "### Code review"

# Gate reasons. A review target's record carries these as its `error` (its `reason` is
# `verify_failed:review_posted`), the strings its post-condition used before it was a gate.
REASON_TARGET_UNDECLARED: Final = "target_undeclared"
REASON_VERIFICATION_FAILED: Final = "review_verification_failed"
REASON_NOT_POSTED: Final = "review_not_posted"

# `Target: <owner>/<repo>#<n>` on a line of its own, the shape `build_review_prompt` emits.
_TARGET_RE = re.compile(
    r"^\s*Target:\s*(?P<owner>[A-Za-z0-9-]+)/(?P<repo>[A-Za-z0-9._-]+)#(?P<number>\d+)\s*$",
    re.MULTILINE,
)


@dataclass(frozen=True, slots=True)
class VerifyTarget:
    owner: str
    repo: str
    number: int

    @property
    def ref(self) -> str:
        """`<owner>/<repo>#<n>`, the form `$ROUTINE_TARGET` and `extra.target` carry."""
        return f"{self.owner}/{self.repo}#{self.number}"

    @property
    def url(self) -> str:
        """The PR's web URL, `$ROUTINE_TARGET_URL`."""
        return f"https://github.com/{self.owner}/{self.repo}/pull/{self.number}"


@dataclass(frozen=True, slots=True)
class VerifyContext:
    """What the runner already knows when the agent has settled. `execute_run` never
    learns a worktree path (herdr owns it), so the worktree and dispatch-time fields
    below stay None there; issue 070's fix-worker gates are their only readers and fail
    closed on None."""

    job: Job
    run_id: str
    started_at: datetime
    report_path: Path
    gh: GhClient
    trusted_review_authors: tuple[str, ...]
    # Known to code when a selector picked it (`pick:`, and so `kind: review`); a routine's
    # agent otherwise chooses its own, so it is parsed from the report's `Target:` line when
    # this is None.
    target: VerifyTarget | None = None
    # Precomputed trusted set; resolved from `trusted_review_authors` plus the gh viewer
    # when None.
    trusted_authors: TrustedAuthors | None = None
    marker: str | None = None
    # Issue 070, set by the gated fix-worker path only: the worktree the worker ran in,
    # the PR head commit when it was dispatched, and the ids of the review threads its
    # prompt listed (None when they could not be fetched).
    worktree_path: Path | None = None
    dispatch_head_sha: str | None = None
    given_thread_ids: tuple[str, ...] | None = None


@dataclass(frozen=True, slots=True)
class VerifyResult:
    gate: VerifyGate
    passed: bool
    reason: Reason | ReasonText | None


def parse_declared_target(text: str) -> VerifyTarget | None:
    """The one `Target:` line a report declares. None when there is none, it is
    malformed, or the report names two different targets (ambiguous reads as undeclared)."""
    targets = {
        VerifyTarget(m["owner"], m["repo"], int(m["number"]))
        for m in _TARGET_RE.finditer(text)
    }
    return targets.pop() if len(targets) == 1 else None


def _fail(reason: Reason | ReasonText) -> GateVerdict:
    return GateVerdict(passed=False, reason=reason)


def is_trusted_review(posted: Comment, *, marker: str, trusted: TrustedAuthors) -> bool:
    """The one definition of "this body is a review" (issue 073): a trusted author's body
    carrying the review marker. `review_posted` adds a freshness bound on top; the
    `oldest_unreviewed_pr` selector uses it as is, so "reviewed" cannot drift between the
    two."""
    body = posted.text.text_from(trusted)
    return body is not None and marker in body


def _trusted_for(ctx: VerifyContext) -> TrustedAuthors:
    if ctx.trusted_authors is not None:
        return ctx.trusted_authors
    return TrustedAuthors.of(ctx.trusted_review_authors, viewer_login=ctx.gh.api_user())


def review_posted(ctx: VerifyContext) -> GateVerdict:
    """Passes when the target PR carries a review or comment from a trusted author that
    was posted at or after the run's start and carries the review marker. The freshness
    check is what stops an older review satisfying a run that posted nothing."""
    target = ctx.target
    if target is None:
        try:
            target = parse_declared_target(ctx.report_path.read_text())
        except OSError, UnicodeDecodeError:
            target = None
    if target is None:
        return _fail(REASON_TARGET_UNDECLARED)

    try:
        trusted = _trusted_for(ctx)
        comments = ctx.gh.comments(
            owner=target.owner, repo=target.repo, number=target.number
        )
    except Exception as e:  # noqa: BLE001 — a probe failure is a failed gate, never a pass
        log.warning("%s: review_posted probe failed: %s", ctx.job.name, e)
        return _fail(REASON_VERIFICATION_FAILED)

    marker = ctx.marker or CODE_REVIEW_HEADER
    # GitHub stamps whole seconds, so a review posted in the run's first second would
    # otherwise compare earlier than the sub-second start.
    since = ctx.started_at.replace(microsecond=0)
    for posted in comments:
        if (
            is_trusted_review(posted, marker=marker, trusted=trusted)
            and posted.created_at is not None
            and posted.created_at >= since
        ):
            return GateVerdict(passed=True)
    return _fail(REASON_NOT_POSTED)


REASON_LEFT_UNCOMMITTED: Final = "worker_left_uncommitted_changes"
REASON_PUSHED_NOTHING: Final = "worker_pushed_nothing"
REASON_WORKER_UNVERIFIED: Final = "worker_verification_failed"
_GIT_STATUS_TIMEOUT_S = 15


def _dirty_paths(wt_path: Path) -> str:
    """`git status --porcelain=v1` output; raises RuntimeError when git cannot answer."""
    try:
        status = subprocess.run(
            ["git", "-C", str(wt_path), "status", "--porcelain=v1"],
            capture_output=True,
            text=True,
            timeout=_GIT_STATUS_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as e:
        raise RuntimeError(f"git status failed: {e}") from e
    if status.returncode != 0:
        raise RuntimeError(f"git status failed: {status.stderr.strip()}")
    return status.stdout


def worktree_status(wt_path: Path) -> tuple[bool, str]:
    """``(clean, detail)`` for a worktree: the one definition of "has uncommitted
    changes", shared by the reuse check and the `worktree_clean` gate. A git failure is
    not clean."""
    try:
        dirty = _dirty_paths(wt_path)
    except RuntimeError as e:
        return False, str(e)
    if dirty.strip():
        return False, "worktree has uncommitted changes"
    return True, ""


def has_uncommitted_changes(wt_path: Path) -> bool:
    """Whether `wt_path` is known to hold uncommitted changes: False when it is clean and
    when git cannot say, unlike `worktree_status`."""
    try:
        return bool(_dirty_paths(wt_path).strip())
    except RuntimeError:
        return False


def worktree_clean(ctx: VerifyContext) -> GateVerdict:
    """Passes when the fix worker left no uncommitted changes in its worktree (issue
    070). A dirty tree is the worker's own leftovers and would wedge every later
    attempt on the same branch."""
    if ctx.worktree_path is None:
        return _fail("worktree_unknown")
    try:
        dirty = _dirty_paths(ctx.worktree_path)
    except RuntimeError as e:
        log.warning("%s: worktree_clean probe failed: %s", ctx.job.name, e)
        return _fail(REASON_WORKER_UNVERIFIED)
    return _fail(REASON_LEFT_UNCOMMITTED) if dirty.strip() else GateVerdict(passed=True)


def pushed_or_replied(ctx: VerifyContext) -> GateVerdict:
    """Passes when the PR head moved since dispatch, or every review thread the worker
    was given has a reply from a trusted author created since (issue 070). A worker that
    answers "won't fix, because ..." has done its job without pushing; one that did
    neither has not. An empty set of given threads proves nothing, so a CI-only fix
    must push."""
    target = ctx.target
    if target is None or ctx.dispatch_head_sha is None:
        return _fail(REASON_WORKER_UNVERIFIED)
    try:
        head = ctx.gh.pull_request(
            owner=target.owner, repo=target.repo, number=target.number
        ).head_sha
        if head is None:
            return _fail(REASON_WORKER_UNVERIFIED)
        if head != ctx.dispatch_head_sha:
            return GateVerdict(passed=True)
        given = ctx.given_thread_ids
        if not given:
            return _fail(REASON_PUSHED_NOTHING)
        trusted = _trusted_for(ctx)
        feedback = ctx.gh.review_feedback(
            owner=target.owner, repo=target.repo, number=target.number
        )
        threads = {t.id: t for t in feedback.threads}
    except Exception as e:  # noqa: BLE001 — a probe failure is a failed gate, never a pass
        log.warning("%s: pushed_or_replied probe failed: %s", ctx.job.name, e)
        return _fail(REASON_WORKER_UNVERIFIED)

    # Whole seconds, same as `review_posted`: GitHub stamps no sub-second part.
    since = ctx.started_at.replace(microsecond=0)
    replied = sum(
        1
        for thread_id in given
        if (t := threads.get(thread_id)) is not None
        and t.has_reply(by=trusted, since=since)
    )
    if replied == len(given):
        return GateVerdict(passed=True)
    return _fail(REASON_PUSHED_NOTHING)


def commented_or_linked(ctx: VerifyContext) -> GateVerdict:
    """Passes when an `issues:opened` worker left evidence the work shipped (issue 078):
    a new comment by a trusted author on the issue since the run started, or a PR
    cross-referenced/connected to the issue since then. Either proves the prompt's
    branch-and-open-a-PR instruction was followed. A probe failure is a failed gate,
    never a pass."""
    target = ctx.target
    if target is None:
        return _fail(REASON_WORKER_UNVERIFIED)
    try:
        trusted = _trusted_for(ctx)
        activity = ctx.gh.issue_activity(
            owner=target.owner, repo=target.repo, number=target.number
        )
    except Exception as e:  # noqa: BLE001 — a probe failure is a failed gate, never a pass
        log.warning("%s: commented_or_linked probe failed: %s", ctx.job.name, e)
        return _fail(REASON_WORKER_UNVERIFIED)

    # Whole seconds, same as `review_posted`/`pushed_or_replied`: GitHub stamps no
    # sub-second part, so a comment in the run's first second must not compare earlier.
    since = ctx.started_at.replace(microsecond=0)

    commented = any(
        c.created_at is not None
        and c.created_at >= since
        and trusted.trusts(c.text.author)
        for c in activity.comments
    )
    if commented or any(when >= since for when in activity.pr_linked_at):
        return GateVerdict(passed=True)
    return _fail(REASON_WORKER_UNVERIFIED)


def report_wellformed(ctx: VerifyContext) -> GateVerdict:
    """Fails an empty report and one with literal `\\n` escapes standing in for newlines
    (the #839 report). A cheap signal of a model that wrote the report without doing the
    work, never a substitute for a real gate."""
    try:
        text = ctx.report_path.read_text()
    except OSError, UnicodeDecodeError:
        return _fail("report_unreadable")
    if not text.strip():
        return _fail("report_empty")
    # A report that merely discusses `\n` (a regex, say) still has real lines.
    real_lines = [line for line in text.splitlines() if line.strip()]
    if "\\n" in text and len(real_lines) <= 1:
        return _fail("report_literal_escapes")
    return GateVerdict(passed=True)


VERIFY_GATES: dict[VerifyGate, Callable[[VerifyContext], GateVerdict]] = {
    "review_posted": review_posted,
    "report_wellformed": report_wellformed,
    "worktree_clean": worktree_clean,
    "pushed_or_replied": pushed_or_replied,
    "commented_or_linked": commented_or_linked,
}


def run_verify_gates(
    names: Iterable[VerifyGate], ctx: VerifyContext
) -> tuple[VerifyResult, ...]:
    """Run every listed gate (none short-circuits) and return each result in order."""
    results: list[VerifyResult] = []
    for name in names:
        try:
            verdict = VERIFY_GATES[name](ctx)
        except Exception as e:  # noqa: BLE001 — a gate that blows up has not passed
            log.warning("%s: verify gate %s raised: %s", ctx.job.name, name, e)
            verdict = _fail(ReasonText(f"gate_error: {e}"))
        # `_fail` above is where a gate's fixed reasons are checked against `Reason`.
        reason = ReasonText(verdict.reason) if verdict.reason else None
        results.append(VerifyResult(name, verdict.passed, reason))
    return tuple(results)
