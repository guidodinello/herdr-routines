# Spec v2 — issue 102: post routine fallback reviews from code

- Issue: `docs/process/issues/102-fallback-review-not-posted.md` (open, runner, medium)
- Run: `20261216T050000Z`
- Scope: this issue only. `docs/plan-v1.md` is background, not the feature.

## Problem

Routine review jobs (`kind: review` / `my_open_prs`, and host-config review jobs such as
`fitted-pr-review`) rely on the agent to run the `code-review` skill and execute its step 8
(post the review via `gh`). When the primary model hits Zen quota the fallback model
(`nvidia/poolside/laguna-xs-2.1`) sometimes finishes the review but never posts it. The
`review_posted` verify gate catches the missing post, so the run is recorded
`failed (verify_failed:review_posted)` instead of `done`, and the PR is left with no review
(and, in the 12-11 shape, with a confusing `reviewed`/`pending-review` label swap done by
the agent).

Evidence (issue 102): 8 fallback runs, 5 `done`, 2 `verify_failed:review_posted` on
`guidodinello/fitted#1448` (2026-12-11, report/review written but nothing posted), 1
`no_report`. The same model failed the same way in pipeline stage 6; issue 098 fixed stage 6
by moving posting into code. This issue applies that model fix to the routine-job path.

## Approach

Adopt the 098 contract for routine review runs whose target is known and whose job carries
the `review_posted` gate: the agent writes a review file; code validates, posts, and labels.
The agent never calls `gh pr review`/`gh api .../reviews` and never changes labels.

### 1. Shared review-file publish module (settles “where 098 code lives”)

Extract the review-file parsing/posting logic from `pipeline_run.py` into a small shared
module, `src/herdr_routines/review_post.py`, so pipeline and routine flows use one
implementation:

- Move/redo the 098 primitives as public API: `REVIEW_FILE_NAME`/schema helpers,
  `read_review_file(path) -> Review` (same validation: JSON object, `body` contains
  `Found N blocking issue(s)` summary line, comments have `path`/positive `line`/`body`;
  ensures `### Code review` header is present), `folded_body(review)`, and a
  `publish_review(gh, *, owner, repo, number, review_file, reviewed_label=..., ensure_marker=None)
  -> PublishResult` (or equivalent) that:
  - reads/validates the file and raises a typed error with reason `review_file_invalid` and a
    clear detail (missing file, unreadable JSON, bad shape / missing summary);
  - resolves head SHA via `gh.pr_view(...).headRefOid` and fails `review_post_failed` when
    the PR/head cannot be read;
  - posts one `COMMENT` review with `commit_id=headRefOid`; on a post error with inline
    comments retries once with comments folded into the body (`path:line` items); if no
    comments or the folded retry fails, fails `review_post_failed`;
  - adds the `reviewed` label only after a successful post; a label-add failure is returned as
    a non-fatal note (review already posted), matching 098.
- `ensure_marker` (optional): when provided, the publisher ensures the marker string is
  present in the posted body (appends it if missing) before posting. Routine review jobs need
  their per-target marker (`<!-- herdr-routine-review ... -->`) for the `review_posted` gate
  and the `my_open_prs` re-review guard; pipeline passes no marker (it relies on the
  `### Code review` header). This keeps marker/header correctness in code, not the model.
- `pipeline_run.py` delegates to the shared module (keeping its `_Abort` mapping / notes
  behavior) so stage 6 keeps identical semantics. Existing pipeline tests continue to pass.

### 2. Routine runner integration (file -> post-by-code -> gate)

Enable file-based posting for routine runs that have a known review target and
`review_posted` in `job.verify` (the affected set: `kind: review` / `my_open_prs`, and
`pick: oldest_unreviewed_pr` jobs; both single-target and multi-target paths).

- `runner.TargetPlacement` gains an optional `review_file: Path | None` (or equivalent) and
  the review marker is preserved. `execute_run` computes a default review-file path next to
  the report for review-gated, target-known runs when none is supplied (e.g.
  `report_path.with_suffix(".review.json")`), exposes it as `ROUTINE_REVIEW_FILE` in the
  prompt substitution/env, and deletes any stale review file before the agent starts (same
  stale-file rule as 098, prevents posting an earlier attempt's review).
- `routine_targets_flow._run_one_target` passes the per-target review file path (next to the
  per-target report) and marker; `routine_flow._run_routine` passes the target/review-file
  context for single-target review jobs so both paths behave the same.
- In `execute_run`, after the agent settles and the report/no_report checks pass, but before
  `review_posted` verify gates run: if a review file is expected for this run, call the
  shared publisher. On `review_file_invalid` / `review_post_failed` return a failed
  `RunOutcome` with that reason and the error detail (no label change, nothing posted on
  invalid/missing file; no label on failed post). On success, continue to verify gates;
  `review_posted` then passes by construction because the fresh trusted marker/header is on
  the PR. The run is not marked done when posting fails.
- The review is posted once per agent settle. The existing same-tick fallback
  (`quota_exhausted` only) is unchanged and does not retry verify/post failures; a missing
  file is a deterministic agent-contract failure, not a quota fallback case.

### 3. Prompt / contract override (settles “how prompt overrides step 8”)

- Update `auto_fix.build_review_prompt()` (engine default for `kind: review`) to the
  file-based contract, mirroring `docs/pipeline/stages/stage-6.md`: run `code-review` steps
  1-7, do NOT post / do NOT label / do NOT call `gh pr review` or `gh api .../reviews`; write
  the JSON review to `$ROUTINE_REVIEW_FILE` (same schema: `body` with
  `Found N blocking issue(s) and M non-blocking note(s).` line, `comments[]` with
  `path/line/body`, clean review = zero counts + empty comments). Keep the per-target marker
  requirement in the body (code also enforces it) and keep the report/Target lines.
- `config.build_prompt` already renders the template; the new `$ROUTINE_REVIEW_FILE` token is
  substituted by the runner (consistent with other `$ROUTINE_*` values). Add the placeholder
  to the engine template; no config-schema change.
- Host-config prompt change (deploy step, not in git): host-configured review jobs that
  override `prompt` (notably `fitted-pr-review` on Pi, `~/.config/herdr-routines/jobs.d/`)
  currently instruct the agent to post the review. They MUST be updated to the same
  file-based instruction (`write JSON to $ROUTINE_REVIEW_FILE`, do not post/label). Because
  code will post-by-file for any review-gated target run, an un-updated prompt that posts
  but writes no file would fail `review_file_invalid`. The PR must list this required
  host-config change for the Pi deploy (exact prompt delta: replace step 8 / “post review”
  instructions with the file-write contract and mention `$ROUTINE_REVIEW_FILE`).

### 4. Selector/label question (settles 12-11 label-swap impact)

`oldest_unreviewed_pr` (`target_selectors.py`) decides “unreviewed” by the presence of a
trusted review body containing `CODE_REVIEW_HEADER` (via `verify.is_trusted_review`), not by
labels. `my_open_prs` guards on the per-target trusted marker / attempt budget, not labels.
Therefore a PR carrying the `reviewed` label but no actual trusted review would still be
selected (not skipped). The 12-11 label swap did not hide #1448 from selection; the harm was
an unreviewed PR wearing a `reviewed` label and repeated failed runs. The new flow prevents
this because code adds `reviewed` only after a successful post; missing/invalid file or failed
post changes no label.

## Files touched

- `src/herdr_routines/review_post.py` (new): shared review-file read/validate/post/label logic.
- `src/herdr_routines/pipeline_run.py`: delegate stage-6 review file handling to
  `review_post.py` (remove duplicated private helpers / keep thin wrappers and `_Abort` mapping).
- `src/herdr_routines/runner.py`: `TargetPlacement.review_file` (and/or review-file arg),
  `ROUTINE_REVIEW_FILE` substitution/env, stale-file deletion, post-by-code step before verify
  gates for review-gated target runs; map publish errors to `RunOutcome` failures.
- `src/herdr_routines/routine_targets_flow.py`: pass per-target review file path/marker into
  placement for multi-target review runs.
- `src/herdr_routines/routine_flow.py`: pass review-file context for single-target
  review-gated runs (so `oldest_unreviewed_pr` + `review_posted` also uses code posting).
- `src/herdr_routines/auto_fix.py`: update `build_review_prompt()` to the file-based step-8
  override (no post/label; write `$ROUTINE_REVIEW_FILE`).
- `tests/test_pipeline_run.py`: adjust imports/expectations only as needed for the refactor
  (behavior unchanged).
- `tests/test_auto_fix.py` (or prompt-focused tests): assert engine review prompt instructs
  file write to `$ROUTINE_REVIEW_FILE` and forbids posting/label changes.
- `tests/test_runner.py` / `tests/test_routine_targets_flow.py` / `tests/test_review_post.py`:
  unit tests for shared publish logic and the routine integration, including the 12-11 shape.

No config schema change. No host-config files in git (deploy note only).

## Risks

- **Host-config deploy ordering:** updated code expects a review file for review-gated target
  runs; an un-updated Pi host prompt that still posts-but-does-not-write-file will fail with
  `review_file_invalid`. Mitigation: land code + update engine prompt together, and list the
  required `fitted-pr-review` (and any other review-job) prompt edit in the PR deploy notes;
  apply host config in the same deploy.
- **Marker/shape mismatch:** routine reviews need the per-target marker while pipeline needs
  the header/summary. Mitigation: shared validator enforces summary; publisher enforces header
  and optional marker injection; tests cover both pipeline and routine marker cases.
- **Double-post/resume:** stale file could be reposted. Mitigation: delete stale review file
  before agent start (both paths) and only post after a fresh settle; keep one-post-per-settle.
- **Label semantics:** adding `reviewed` only after post means a failed post leaves no label
  (desired) but also means no “review attempted” signal; this matches acceptance and avoids the
  12-11 false-reviewed state. `oldest_unreviewed_pr`/`my_open_prs` remain marker-based, so no
  selection regression.
- **422 folding changes content:** folded inline comments move into body (same as 098); gate 6
  / marker checks still pass because tags/marker remain in body. Covered by shared tests.
- **Refactor regression in pipeline stage 6:** mitigated by keeping stage-6 tests green and
  delegating rather than reimplementing behavior.

## Acceptance mapping

- Valid review file -> code posts review (clean included), adds `reviewed` only after post
  succeeds: shared publisher + routine runner hook + tests.
- Missing/invalid file or failed post -> fail with clear reason, no label change: typed
  `review_file_invalid` / `review_post_failed` outcomes; tests assert no label/add-review side
  effects.
- Fallback-model run no longer ends `verify_failed:review_posted` for a finished review;
  12-11 shape pinned: report written, no review file/nothing posted => `review_file_invalid`
  (not `verify_failed:review_posted`), no post, no label.
- Host-config prompt change listed in PR for Pi deploy (this spec names it).
- `scripts/ci-check.sh` green.

## Acceptance criteria

1. A valid review JSON file (including a clean review with zero blocking/non-blocking findings and empty comments) is read/validated by the shared publisher, posted by code as a `COMMENT` review on the PR head SHA, and the `reviewed` label is added only after the post succeeds; the posted body preserves the `### Code review` header and the required summary line reporting blocking/non-blocking counts. Test: `test_publish_review_posts_clean_review_and_adds_label_after_success`
2. The shared publisher enforces the review schema (JSON object, `body` containing a `Found N blocking issue(s)` summary line, comments with `path`/positive `line`/`body`) and, when configured, ensures the per-target marker is present in the posted body; a missing/invalid review file fails with reason `review_file_invalid` and posts nothing / adds no label. Test: `test_publish_review_invalid_or_missing_file_fails_without_side_effects`
3. A review post failure (including a 422 inline-comment rejection that also fails the folded-body retry, or a head-SHA/PR-read failure) fails with reason `review_post_failed`, posts no successful review, and makes no label change. Test: `test_publish_review_post_failure_fails_without_label_change`
4. For a routine review-gated run with a known target (`review_posted` gate, single- or multi-target), the runner computes/exposes `$ROUTINE_REVIEW_FILE` (next to the report), deletes any stale review file before the agent starts, invokes code posting after a settled report and before verify gates, and records success only when posting succeeds (so `review_posted` passes by construction). Test: `test_execute_run_review_gated_target_posts_review_file_before_verify`
5. The 12-11 fallback shape is pinned: the agent writes a report but no review file / posts nothing; the run fails with reason `review_file_invalid` (not `verify_failed:review_posted`), no review is posted, and no `reviewed` label is added. Test: `test_execute_run_missing_review_file_fails_review_file_invalid_no_post_no_label`
6. The engine review prompt (`build_review_prompt`) uses the file-based contract: instructs running `code-review` steps 1-7, forbids posting/labeling/`gh pr review`/`gh api .../reviews`, requires writing valid JSON to `$ROUTINE_REVIEW_FILE` with the blocking/non-blocking summary line and `path/line/body` comments (preserving blocking/non-blocking confidence tiers in findings), and keeps the per-target marker/report/Target lines. Test: `test_build_review_prompt_uses_file_contract_and_forbids_posting`
7. The PR deploy notes list the required host-config prompt update for Pi review jobs that override `prompt` (notably `fitted-pr-review` in `~/.config/herdr-routines/jobs.d/`): replace post/label instructions with the file-write contract naming `$ROUTINE_REVIEW_FILE`; no host-config files are changed in git. Test: `test_spec_documents_host_config_prompt_deploy_note`

## Changelog v1→v2

- Bumped spec to v2 for the stage-2 review pass.
- Added explicit `## Acceptance criteria` with numbered, test-named items covering shared publisher validation/posting, label-only-after-success, invalid/missing file and post-failure no-side-effect behavior, runner integration (env/stale-file deletion/post-before-verify), the 12-11 fallback no-file shape, and the engine prompt file-based contract.
- Made the review contract explicit about preserving blocking/non-blocking finding tiers and the confidence-tagged finding content produced by code-review (confidence: tiers present in review findings), alongside the required summary line.
- Kept the v1 problem/approach/risks/host-config deploy-note content intact; clarified acceptance mapping into testable criteria without changing scope.
