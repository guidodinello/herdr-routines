"""Select the next open issue from docs/process/issues/ for the pipeline's stage 0.

Pure filesystem + YAML frontmatter parsing: no HerdrClient, no `herdr` binary,
mirrors gc.py's "no Herdr server required" posture so this stays usable from the
launcher before any workspace/pane exists. `gh` is fine (gc.py already calls it for
its own PR checks) — it's the Herdr *server* this stays independent of.

See docs/process/README.md for the frontmatter convention and ROADMAP.md's
"Autonomous task selection for the pipeline" for why this exists and what
promoting it beyond a manually-invoked helper is still gated on.

Issue 040: a claim (`claims.py`, issue 041) is a lease, not a permanent hold. A run
that dies before opening a PR must not orphan the issue it picked forever, so a
claim older than `LEASE_HOURS` becomes reclaimable once neither an open PR nor an
in-flight pipeline run still references it — see `reclaim_stale_claims`.
"""

import re
import sys
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TextIO

import yaml

from herdr_routines.claims import (
    Claim,
    default_claims_path,
    load_claims,
    locked_claims,
)
from herdr_routines.github import GitHubError, own_open_prs
from herdr_routines.pipeline_state import (
    default_worktrees_root,
    read_run,
    run_id_from_branch,
    runs_in_flight,
    state_path,
)

FRONTMATTER_DELIM = "---"
OPEN_STATUS = "open"
REQUIRED_FIELDS = ("id", "title", "status", "priority", "area")
PRIORITY_ORDER = {"high": 0, "medium": 1, "low": 2}

# Issue 040 lease length: the pipeline's own deadline is launch + 7h
# (docs/pipeline/orchestrator-prompt.md), and pipeline_watchdog.py adds a 30min grace
# past that before treating a run as stalled. 12h is a comfortable margin past both —
# long enough that a run that is merely slow is never reclaimed mid-flight, short
# enough that a genuinely dead run does not orphan its issue for days.
LEASE_HOURS = 12.0


# PR titles/bodies in this repo carry the issue id verbatim, e.g. "(issue 041)"
# (see PR #93, #92, #90) — this is the only correlation available between a claim
# (keyed by issue id) and a PR (which is not otherwise linked to the issue). Matched
# as an int so "041" (a claim's issue id) and a differently-padded "41" in prose agree.
_ISSUE_REF_PATTERN = re.compile(r"issues?\s+(\d+)", re.IGNORECASE)


class IssueParseError(Exception):
    """Raised when an issue file is missing or has malformed frontmatter."""


@dataclass(frozen=True, slots=True)
class Issue:
    id: str
    title: str
    status: str
    priority: str
    path: Path
    body: str

    @property
    def sort_key(self) -> tuple[int, str]:
        """Highest priority first, then lowest id — unknown priorities sort last."""
        return (PRIORITY_ORDER.get(self.priority, len(PRIORITY_ORDER)), self.id)


def parse_issue(path: Path) -> Issue:
    text = path.read_text()
    if not text.startswith(f"{FRONTMATTER_DELIM}\n"):
        raise IssueParseError(f"{path}: missing frontmatter delimiter")
    _, _, rest = text.partition(f"{FRONTMATTER_DELIM}\n")
    frontmatter_text, sep, body = rest.partition(f"\n{FRONTMATTER_DELIM}\n")
    if not sep:
        raise IssueParseError(f"{path}: unterminated frontmatter")
    frontmatter = yaml.safe_load(frontmatter_text)
    if not isinstance(frontmatter, dict):
        raise IssueParseError(f"{path}: frontmatter is not a mapping")
    missing = [key for key in REQUIRED_FIELDS if key not in frontmatter]
    if missing:
        raise IssueParseError(f"{path}: missing required field(s) {missing}")
    return Issue(
        id=str(frontmatter["id"]),
        title=str(frontmatter["title"]),
        status=str(frontmatter["status"]),
        priority=str(frontmatter["priority"]),
        path=path,
        body=body.strip(),
    )


def load_issues(issues_dir: Path) -> list[Issue]:
    """All issues in issues_dir, sorted by filename. Raises if the dir has no .md files."""
    paths = sorted(issues_dir.glob("*.md"))
    if not paths:
        raise IssueParseError(f"{issues_dir}: no issue files found")
    return [parse_issue(p) for p in paths]


def select_next(
    issues: list[Issue],
    claimed_ids: frozenset[str] = frozenset(),
    pipeline_pr_ids: frozenset[int] | None = None,
) -> Issue | None:
    """Highest-priority, lowest-id issue with status == 'open' and not already
    claimed (issue 041: a claim no longer changes `status`, so it must be
    checked separately here); None if nothing open and unclaimed.

    `pipeline_pr_ids` (issue 028, re-scoped): issue ids already referenced by an
    open `auto/pipeline-*` PR — treated as claimed even when `claims.py` holds
    no claim for them. Compared as ints so "028" and 28 agree.
    """
    pipeline_set: frozenset[int] = pipeline_pr_ids or frozenset()

    def _excluded_by_pipeline(issue: Issue) -> bool:
        try:
            return int(issue.id) in pipeline_set
        except ValueError:
            return False  # non-numeric id can't match a pipeline PR's issue ref

    open_issues = [
        issue
        for issue in issues
        if issue.status == OPEN_STATUS
        and issue.id not in claimed_ids
        and not _excluded_by_pipeline(issue)
    ]
    if not open_issues:
        return None
    return min(open_issues, key=lambda issue: issue.sort_key)


def render_feature_idea(issue: Issue) -> str:
    """FEATURE_IDEA text for the pipeline orchestrator's stage 1 input (spec.md, orchestrator-prompt.md)."""
    return f"{issue.title} (herdr-routines issue {issue.id}, {issue.path.as_posix()}).\n\n{issue.body}"


def open_pr_issue_ids(repo: Path) -> frozenset[int] | None:
    """Issue ids referenced by the title or body of a currently-open PR this account
    opened from a branch in this repository (see `github.own_open_prs`), via one batched
    `gh pr list` call (flat cost regardless of how many claims need checking).

    Returns `None` on any `gh` failure — not an empty set. A claim's reclaim check
    must fail *safe*: an unknown answer means "assume a PR might still be open, keep
    the claim", never "no open PR found, release it". Getting this backwards would
    let a stale-lease reclaim silently re-pick an issue with a live PR awaiting human
    merge review.
    """
    try:
        prs = own_open_prs(repo)
    except GitHubError:
        return None
    refs: set[int] = set()
    for pr in prs:
        text = f"{pr.title}\n{pr.body}"
        refs.update(int(m.group(1)) for m in _ISSUE_REF_PATTERN.finditer(text))
    return frozenset(refs)


def pipeline_open_pr_issue_ids(
    repo: Path,
    *,
    worktrees_root: Path | None = None,
) -> frozenset[int] | None:
    """Issue ids referenced by open `auto/pipeline-*` PRs this account opened from a
    branch in this repository, via a single batched `gh pr list` call (issue 028,
    re-scoped; author/fork scoping per `github.own_open_prs`).

    The exclusion is unconditional and fail-open: a `gh` failure warns to stderr
    and returns ``None`` so the caller can pick anyway, rather than bricking the
    nightly run on a transient GitHub outage.

    Structural derivation is preferred where possible (the run's state already
    records the issue for the run id embedded in the branch name), with
    PR title/body parsing as a fallback when no structural record exists — the
    PR body convention ("Closes issue NN — the `status: done` flip rides this PR")
    is prose and less reliable than the branch/run record, so it is only the
    fallback, not the primary. The header comment on the fallback branch says so.
    When neither structural nor prose yields an id, the PR is ignored (no guess).

    Any `gh` failure returns ``None`` (unknown), not an empty set.
    """
    try:
        prs = own_open_prs(repo)
    except GitHubError as exc:
        print(f"warning: {exc}", file=sys.stderr)
        return None

    resolved_worktrees_root = worktrees_root or default_worktrees_root()

    refs: set[int] = set()
    for pr in prs:
        run_id = run_id_from_branch(pr.head_ref)
        if run_id is None:
            continue  # non-pipeline open PR never excludes (028 criterion 3)

        # Structural path: headRefName -> run_id -> the run's state -> its issue. A
        # finished run counts too: its open PR is why the issue is still taken.
        path = state_path(resolved_worktrees_root, run_id)
        run = read_run(path) if path is not None else None
        if run is not None and run.issue_id is not None:
            refs.add(int(run.issue_id))
            continue

        # Fallback: PR title/body prose convention — less reliable, so only when
        # no structural record exists (see docstring).
        text = f"{pr.title}\n{pr.body}"
        refs.update(int(m.group(1)) for m in _ISSUE_REF_PATTERN.finditer(text))
    return frozenset(refs)


@dataclass(frozen=True, slots=True)
class ReclaimedPick:
    """One claim released by `reclaim_stale_claims` — issue 040 acceptance criterion 4
    needs this surfaced, not silently dropped."""

    issue_id: str
    claimed_at: datetime


def reclaim_stale_claims(
    claims: dict[str, Claim],
    *,
    repo: Path,
    worktrees_root: Path | None = None,
    reports_dir: Path | None = None,
    now: datetime | None = None,
    lease_hours: float = LEASE_HOURS,
) -> list[ReclaimedPick]:
    """Release every claim older than `lease_hours` that has neither an open PR nor an
    in-flight pipeline run still referencing it (issue 040). Mutates `claims` in place:
    the caller holds `claims.locked_claims`, which persists the releases.

    The dying-process-never-runs-cleanup case this exists for means reclamation must
    not depend on any cooperation from the run that claimed the issue — it is a pure
    read of `claimed_at` (the lease) plus two independent, currently-true facts (open
    PR, in-flight run), never a flag the crashed run itself would have had to set.

    A `gh` failure aborts the whole pass with no releases (see `open_pr_issue_ids`) —
    fail safe, not fail open: an unanswerable "is there a PR" is not evidence there
    isn't one.
    """
    resolved_now = now or datetime.now(UTC)
    stale = {
        issue_id: claim
        for issue_id, claim in claims.items()
        if resolved_now - claim.claimed_at >= timedelta(hours=lease_hours)
    }
    if not stale:
        return []
    open_pr_ids = open_pr_issue_ids(repo)
    if open_pr_ids is None:
        return []
    inflight_ids = {run.issue_id for run in runs_in_flight(worktrees_root, reports_dir)}
    reclaimed: list[ReclaimedPick] = []
    for issue_id, claim in stale.items():
        if int(issue_id) in open_pr_ids or issue_id in inflight_ids:
            continue
        del claims[issue_id]
        reclaimed.append(ReclaimedPick(issue_id=issue_id, claimed_at=claim.claimed_at))
    return reclaimed


@dataclass(frozen=True, slots=True)
class PickResult:
    """A successful pick, as data. `issue` is what lets a caller that needs
    `feature_source` read the issue's own path instead of scraping it back out of the
    rendered `feature_idea` (issue 054 phase A: the pipeline launcher needs both)."""

    issue: Issue
    feature_idea: str
    reclaimed: tuple[ReclaimedPick, ...]


def select_and_claim_feature(
    issues_dir: Path,
    mark: bool = False,
    claims_path: Path | None = None,
    repo: Path | None = None,
    worktrees_root: Path | None = None,
    reports_dir: Path | None = None,
    now: datetime | None = None,
    on_reclaim: Callable[[ReclaimedPick], None] | None = None,
) -> PickResult | None:
    """The structured core behind `pick-feature`: returns the picked `Issue` (already
    claimed when `mark`) plus the reclaims it performed, or `None` when there is nothing
    to pick. Raises `IssueParseError` when `issues_dir` itself is unusable.

    `run_pick_feature` is a thin printer over this (signature, stdout, stderr and exit
    codes unchanged); `pipeline_prepare` is the other caller, and it needs the `Issue`
    itself so the `feature_source` of the run's state is a return value rather than text
    recovered from a human-readable rendering.

    `on_reclaim` is called for every released stale claim as it happens — including on a
    run that ends up picking nothing, where there is no `PickResult` to carry them — so
    issue 040's "a reclaim must be visible, never silent" holds for both callers.
    """
    resolved_claims_path = (
        claims_path if claims_path is not None else default_claims_path()
    )
    issues = load_issues(issues_dir)
    # `mark` makes the whole reclaim -> select -> claim a single locked transaction so two
    # concurrent pickers cannot choose the same issue or drop each other's claim.
    with (
        locked_claims(resolved_claims_path)
        if mark
        else nullcontext(load_claims(resolved_claims_path))
    ) as claims:
        reclaimed: list[ReclaimedPick] = []
        if mark:
            reclaimed = reclaim_stale_claims(
                claims,
                repo=repo if repo is not None else Path.cwd(),
                worktrees_root=worktrees_root,
                reports_dir=reports_dir,
                now=now,
            )
            for reclaim in reclaimed:
                if on_reclaim is not None:
                    on_reclaim(reclaim)
        claimed_ids = frozenset(claims)
        # Issue 028 re-scoped: an issue with an open auto/pipeline-* PR is treated as
        # claimed even when claims.py holds no claim for it. Unconditional, batched,
        # fail-open (warn and pick anyway on gh failure).
        pipeline_pr_ids: frozenset[int] | None
        try:
            pipeline_pr_ids = pipeline_open_pr_issue_ids(
                repo if repo is not None else Path.cwd(),
                worktrees_root=worktrees_root,
            )
        except (
            OSError,
            RuntimeError,
            ValueError,
        ) as exc:  # defensive: never let a PR lookup brick the pick
            print(f"warning: pipeline PR lookup failed: {exc}", file=sys.stderr)
            pipeline_pr_ids = None
        if pipeline_pr_ids is None:
            # gh failure already warned inside pipeline_open_pr_issue_ids; for any
            # other None path (e.g. no repo), ensure at least one warning so the
            # fail-open is visible. If we already warned, this is harmless noise.
            # We only warn once: check if stderr already got a warning in this call
            # is fragile, so just treat None as "unknown — pick anyway" without an
            # extra warning when the helper already warned. The helper always warns
            # on None, except when called with a non-existent repo path that still
            # returns a real gh failure shape. So here: no extra warning.
            pipeline_pr_ids = frozenset()
        picked = select_next(issues, claimed_ids, pipeline_pr_ids)
        if picked is None:
            return None
        if mark:
            claims[picked.id] = Claim(
                issue_id=picked.id, claimed_at=now or datetime.now(UTC)
            )
        return PickResult(
            issue=picked,
            feature_idea=render_feature_idea(picked),
            reclaimed=tuple(reclaimed),
        )


def run_pick_feature(
    issues_dir: Path,
    mark: bool = False,
    out: TextIO | None = None,
    claims_path: Path | None = None,
    repo: Path | None = None,
    worktrees_root: Path | None = None,
    reports_dir: Path | None = None,
    now: datetime | None = None,
    notify: Callable[[ReclaimedPick], None] | None = None,
) -> int:
    """Entry point behind `herdr-routines pick-feature`.

    A printer over `select_and_claim_feature`, and the reason that function exists
    structured: the picked `Issue` — and therefore `state.json`'s `feature_source` — is
    not recoverable from this command's `int` return (issue 054 phase A).

    A pick is recorded as a claim in `claims_path` (default
    `claims.default_claims_path()`), never as an edit to the issue file in
    `$REPO_PARENT` (issue 041: that edit collided with the implementing PR's own
    edit to the same line once merged). `$REPO_PARENT` stays a clean mirror of
    `origin/main`, and a claimed issue is skipped by future picks until it either
    lands as `status: done` on `main` or its claim is released (issue 040).

    With `mark=True`, stale claims are reclaimed first (see `reclaim_stale_claims`) so
    a run that died before opening a PR does not orphan its issue forever — gated on
    `mark` so a read-only pick (no `--mark-in-progress`) never mutates someone else's
    claim. Each reclaim is printed to stderr and, if `notify` is given, passed to it
    (issue 040 acceptance criterion 4: a reclaim must be visible, never silent).
    """
    # Resolved lazily so callers that swap sys.stdout (pytest capsys) are honored.
    stream: TextIO = out if out is not None else sys.stdout

    def _surface_reclaim(reclaimed: ReclaimedPick) -> None:
        print(
            f"reclaimed stale claim: issue {reclaimed.issue_id} "
            f"(claimed {reclaimed.claimed_at.isoformat()}, "
            "no open PR, no in-flight run)",
            file=sys.stderr,
        )
        if notify is not None:
            notify(reclaimed)

    try:
        picked = select_and_claim_feature(
            issues_dir,
            mark=mark,
            claims_path=claims_path,
            repo=repo,
            worktrees_root=worktrees_root,
            reports_dir=reports_dir,
            now=now,
            on_reclaim=_surface_reclaim,
        )
    except IssueParseError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    if picked is None:
        print("no open issues", file=sys.stderr)
        return 1
    stream.write(picked.feature_idea + "\n")
    return 0
