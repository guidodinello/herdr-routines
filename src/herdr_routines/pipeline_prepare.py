"""Pre-flight for the overnight feature pipeline, in code (issue 054 phase A).

Everything the pipeline used to ask the orchestrator *model* to do before stage 1 —
sync the parent clone, pick and claim the feature, create the shared worktree and
workspace, write the run's state — happens here instead, in a subcommand the launcher
runs **before any agent exists**, and the resolved values are handed to the prompt as
`KEY=VALUE` lines instead of being recomputed by a model. See
`docs/pipeline/runs/20260930T050000Z/spec.md` §"Approach" and
`docs/pipeline/orchestrator-prompt.md`'s (now trimmed) Prerequisite section.

Order matches the prompt's old Prerequisite order exactly — sync → pick → worktree +
workspace → state file — with one deliberate change: the worktree is created *after*
the pick, so a night with an empty backlog costs no worktree, no workspace and no
state file, only the terminal report (issue 052). Sync and pick need no Herdr server;
the worktree/workspace steps are the first that do, which is why they sit last.

The non-`ok` paths write the terminal report themselves, in the same shape
`scripts/pipeline-launch.sh` uses for its own stubs, so `tick` reconciles them on the
usual later tick instead of waiting out the deadline.
"""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Literal

from logger import get_logger

from herdr_routines.herdr import HerdrClient, HerdrCliError, list_opencode_models
from herdr_routines.pick_feature import (
    IssueParseError,
    ReclaimedPick,
    select_and_claim_feature,
)
from herdr_routines.pipeline_stages import STAGES
from herdr_routines.pipeline_state import create_state, pipeline_branch, write_report
from herdr_routines.repos import _fetch_and_fast_forward

log = get_logger(__name__)

DEFAULT_ISSUES_DIR = "docs/process/issues"

# The environment the shared workspace must be forked with, or every `herdr` call made
# from inside an agent in it settles `blocked` (docs/pipeline/design.md).
SHARED_WORKSPACE_ENV = {"HERDR_ENV": "1"}

# Exit codes. The launcher branches on these and nothing else; `2` is argparse's own
# usage code and is deliberately not redefined here.
EXIT_PREPARED = 0
EXIT_FAILURE = 1
EXIT_NO_FEATURE = 3


def opencode_models() -> set[str]:
    """Every model id `opencode models` lists; raises `RuntimeError` when unverifiable
    (see `herdr.list_opencode_models`)."""
    return list_opencode_models()


@dataclass(frozen=True, slots=True)
class PrepareResult:
    """A run's terminal disposition, the same shape as `runner.RunOutcome` (the existing
    convention for "how did this run end"). Every field beyond `outcome` is None on a
    non-`ok` outcome, because a skipped or failed prepare got no further than the step
    that stopped it."""

    outcome: Literal["ok", "no_feature", "sync_failed", "prepare_failed"]
    feature_idea: str | None
    feature_source: str | None
    issue_id: str | None
    worktree: str | None
    branch: str | None
    workspace_id: str | None
    state_path: Path | None
    reclaimed: tuple[ReclaimedPick, ...]


def prepare_run(
    *,
    run_id: str,
    repo_parent: Path,
    report: Path,
    deadline_epoch: int,
    base: str = "main",
    issues_dir: str | Path = DEFAULT_ISSUES_DIR,
    client: HerdrClient | None = None,
    claims_path: Path | None = None,
    worktrees_root: Path | None = None,
    reports_dir: Path | None = None,
    now: datetime | None = None,
    available_models: Callable[[], set[str]] | None = None,
) -> PrepareResult:
    """Sync, pick, create the worktree+workspace, write the run's state. Never raises: a
    failure is a `PrepareResult` plus a terminal report at `report`, which is the file
    `tick` reconciles this run from.

    `client` is the seam that keeps this testable with no `herdr` binary on `PATH`
    (only the worktree/workspace steps use it). `deadline_epoch` has no default and is
    never computed here — the launcher forwards tick's value verbatim, so a prepare
    invocation can never invent a deadline (the failure that reaped a live run on
    2026-09-28)."""
    resolved_client = client if client is not None else HerdrClient()
    issues_path = Path(issues_dir)
    issues_root = (
        issues_path if issues_path.is_absolute() else repo_parent / issues_path
    )
    branch = pipeline_branch(run_id)
    reclaim_lines: list[str] = []
    claimed_issue_id: str | None = None

    def _reclaim_line(reclaimed: ReclaimedPick) -> None:
        reclaim_lines.append(
            f"reclaimed stale claim: issue {reclaimed.issue_id} "
            f"(claimed {reclaimed.claimed_at.isoformat()}, "
            "no open PR, no in-flight run)"
        )

    def _failed(
        outcome: Literal["no_feature", "sync_failed", "prepare_failed"],
        outcome_marker: str,
        reason: str,
    ) -> PrepareResult:
        # "Never raises" is the contract `_cmd_pipeline_prepare`'s exit-code table is
        # built on, so an unwritable report path must not escape as NotADirectoryError
        # and leave the launcher with a non-{0,3,1,2} exit and no report to reconcile.
        # Degrade to log-only: the run is lost either way, but the failure is still loud.
        try:
            write_report(
                report,
                run_id=run_id,
                outcome=outcome_marker,
                lines=[
                    f"reason: {reason}",
                    # Once step 2 has claimed, the morning report has to say *which*
                    # issue went into the claimed set — the claim self-heals via
                    # `reclaim_stale_claims`, but a silent claim is exactly what issue
                    # 040 forbids. Absent before the pick, so the two are never confused.
                    *(
                        [f"claimed issue: {claimed_issue_id}"]
                        if claimed_issue_id is not None
                        else []
                    ),
                    *reclaim_lines,
                ],
                title="pipeline-prepare report",
            )
        except OSError as e:
            log.error(
                "pipeline-prepare: could not write the terminal report at %s: %s",
                report,
                e,
            )
        return PrepareResult(
            outcome=outcome,
            feature_idea=None,
            feature_source=None,
            issue_id=None,
            worktree=None,
            branch=None,
            workspace_id=None,
            state_path=None,
            reclaimed=(),
        )

    # 1. sync — the same primitive `ensure_repo` uses. Deliberate even
    # though tick already synced at dispatch: that ran in tick's process on tick's
    # checkout, while the branch-off happens here, later, from a different checkout.
    try:
        _fetch_and_fast_forward(repo_parent, base=base)
    except (RuntimeError, OSError) as e:
        log.error("pipeline-prepare: repo sync failed for %s: %s", repo_parent, e)
        return _failed("sync_failed", "failed (repo_sync_failed)", str(e))

    # 1b. every stage model is one opencode still lists. Free models are withdrawn or
    # renamed without notice (2026-10-01: muse-spark-1.2-contributor-free and
    # x-preview-f-free both vanished), and a stage that cannot start its model fails
    # hours into the night after the issue is claimed. Checked before the claim so a
    # bad model costs a report and nothing else. Membership only — a listed model whose
    # free quota is gone is the stage loop's quota fast-fail to catch. Fallbacks too:
    # opencode 1 started an unlisted `-m` on its default model without an error (opencode 2
    # accepts an unlisted id on `session.create` and fails at the first prompt), so run
    # 20261110T050000Z's fallback to a withdrawn kimi-k3 silently retried big-pickle,
    # the model whose quota had just run out.
    stage_models = sorted(
        {
            m
            for spec in STAGES
            for m in (spec.model, spec.fallback_model)
            if m is not None
        }
    )
    try:
        # Looked up at call time (not bound as the default) so tests can stub it.
        listed = (available_models or opencode_models)()
    except RuntimeError as e:
        log.error("pipeline-prepare: could not list opencode models: %s", e)
        return _failed("prepare_failed", "failed (stage_models_unverifiable)", str(e))
    missing = [model for model in stage_models if model not in listed]
    if missing:
        log.error("pipeline-prepare: stage model(s) not offered: %s", missing)
        return _failed(
            "prepare_failed",
            "failed (stage_model_unavailable)",
            "opencode no longer lists stage model(s) "
            f"{', '.join(missing)} — update pipeline_stages.STAGES",
        )

    # 2. pick + claim (out of tree; the issue file is never edited).
    try:
        picked = select_and_claim_feature(
            issues_root,
            mark=True,
            claims_path=claims_path,
            repo=repo_parent,
            worktrees_root=worktrees_root,
            reports_dir=reports_dir,
            now=now,
            on_reclaim=_reclaim_line,
        )
    except IssueParseError as e:
        log.error("pipeline-prepare: could not read %s: %s", issues_root, e)
        return _failed("prepare_failed", "failed (issues_unreadable)", str(e))
    if picked is None:
        log.info("pipeline-prepare: no feature to build in %s", issues_root)
        return _failed(
            "no_feature",
            "skipped (no_feature)",
            f"no open unclaimed issue in {Path(issues_dir).as_posix()}",
        )
    # The claim is on disk from here on, so every later `_failed` records it.
    claimed_issue_id = picked.issue.id

    # 3. shared worktree + branch, then the shared workspace (first step needing Herdr).
    try:
        worktree = resolved_client.worktree_create_full(
            cwd=str(repo_parent), branch=branch, base=base
        )
        workspace_id = _ensure_shared_workspace(
            resolved_client, cwd=worktree.path, label=f"pipeline-{run_id}"
        )
    except (HerdrCliError, OSError) as e:
        log.error("pipeline-prepare: worktree/workspace setup failed: %s", e)
        return _failed("prepare_failed", "failed (worktree_setup_failed)", str(e))

    # 4. the run's state file.
    # Absolute, because the watchdog derives the resume's prompts dir as
    # `<repo_parent>/docs/pipeline/stages` from that file alone and deliberately never
    # loads tick's config or guesses from the worktree (issue 068).
    try:
        state_path = create_state(
            Path(worktree.path),
            run_id=run_id,
            branch=worktree.branch,
            shared_workspace=workspace_id,
            deadline_epoch=deadline_epoch,
            repo_parent=(
                repo_parent if repo_parent.is_absolute() else repo_parent.resolve()
            ),
            issue_source=_feature_source(picked.issue.path, repo_parent),
            report=report,
            reports_dir=reports_dir,
        )
    except OSError as e:
        log.error("pipeline-prepare: could not write the state file: %s", e)
        return _failed("prepare_failed", "failed (state_write_failed)", str(e))

    log.info(
        "pipeline-prepare: run %s prepared on %s (issue %s, worktree %s)",
        run_id,
        branch,
        picked.issue.id,
        worktree.path,
    )
    return PrepareResult(
        outcome="ok",
        feature_idea=picked.feature_idea,
        feature_source=_feature_source(picked.issue.path, repo_parent),
        issue_id=picked.issue.id,
        worktree=worktree.path,
        branch=worktree.branch,
        workspace_id=workspace_id,
        state_path=state_path,
        reclaimed=picked.reclaimed,
    )


def render_prepared_values(result: PrepareResult) -> str:
    """The resolved values as `KEY=VALUE` lines for the launcher to append to the
    orchestrator's prompt header. This is a machine-parsed stdout contract, unlike every
    other `herdr-routines` command's human output — the values have to cross a shell
    boundary into a prompt, and a `KEY: value` table would be ambiguous there.

    Values are single-line: `\\` and newlines are escaped, so `FEATURE_IDEA`'s
    multi-paragraph body survives the round trip without breaking the line format. Logs
    go to stderr and never land here (the launcher redirects them to the run log)."""
    pairs = (
        ("FEATURE_IDEA", result.feature_idea),
        ("FEATURE_SOURCE", result.feature_source),
        ("ISSUE_ID", result.issue_id),
        ("WT", result.worktree),
        ("BRANCH", result.branch),
        ("SHARED_WS", result.workspace_id),
        ("STATE_JSON", str(result.state_path) if result.state_path else None),
    )
    return "\n".join(f"{key}={_escape_value(value)}" for key, value in pairs)


def _escape_value(value: str | None) -> str:
    if not value:
        return ""
    return value.replace("\\", "\\\\").replace("\r", "").replace("\n", "\\n")


def _feature_source(issue_path: Path, repo_parent: Path) -> str:
    """The picked issue's path relative to `$REPO_PARENT` — the
    `docs/process/issues/NNN-….md` form the run's state has always recorded, and the one
    `pipeline_state` reads the issue id from."""
    try:
        return issue_path.relative_to(repo_parent).as_posix()
    except ValueError:
        return issue_path.as_posix()


def _ensure_shared_workspace(client: HerdrClient, *, cwd: str, label: str) -> str:
    """Locate-or-create the run's shared workspace: the one carrying this run's label
    *and* rooted at this run's worktree.

    Both conditions, never the label alone. `scripts/pipeline-launch.sh` creates a
    second workspace with the identical `pipeline-{run_id}` label for the orchestrator,
    rooted at `$REPO_PARENT`, so a label-only match can hand back that one — and every
    stage worker spawned into it would operate on the parent clone instead of the run's
    branch. Equally, `worktree create` already opens a workspace *on the worktree* and
    reports it as `worktree.open_workspace_id`, so a path-only match can hand back that
    one instead — a workspace not forked with `HERDR_ENV=1`, in which every `herdr` call
    from inside an agent settles `blocked` (docs/pipeline/design.md).

    `herdr workspace list` carries no `cwd` key (live `herdr 0.8.2`); `worktree.
    checkout_path` is the nearest real one, and it is absent entirely for a workspace
    whose cwd is not a checkout."""
    for entry in client.workspace_list():
        if entry.get("label") != label:
            continue
        if entry.get("worktree", {}).get("checkout_path") != cwd:
            continue
        workspace_id = entry.get("workspace_id")
        if workspace_id:
            return workspace_id
    return client.workspace_create(cwd=cwd, label=label, env=SHARED_WORKSPACE_ENV)
