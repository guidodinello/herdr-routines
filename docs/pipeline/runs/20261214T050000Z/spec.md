# Spec v1 — 20261214T050000Z — `oldest_unreviewed_pr` can skip PRs by label

Status: v1, stage 1. Implements
[issue 101](../../../process/issues/101-oldest-unreviewed-pr-skip-labels.md) only.
Background: `docs/plan-v1.md` describes the project, not this feature.

## Problem

The `oldest_unreviewed_pr` selector (`target_selectors.py`) skips only drafts and
bot-authored PRs. A release PR — `development` → `main`, label `release` — bundles PRs
that were each reviewed already, so reviewing it again spends a full run and finds
nothing new.

On the Pi, fitted#1448 (12 commits) took three review runs on 2026-12-11/12: two hit the
free quota and both fallback runs (`laguna-xs-2.1`, 80% of its context) ended
`verify_failed:review_posted`; one fallback report says the review "would be posted"
without a review landing. A label-based skip avoids the cost entirely.

The selector's PR listing (`GhClient.pr_list`) already requests `labels` for the
`github_event` `prs:labels` poll, so no new `gh` field or extra call is required.

## Approach

1. Add a per-job key `pick_skip_labels`: a list of non-empty label names, default `[]`.
   When present it requires the job's resolved `pick` to be exactly
   `oldest_unreviewed_pr`; any other pick (`null`, `my_open_prs`, the `kind: review`
   sugar, or a non-routine kind that does not run a selector) is a `ConfigError` naming
   the key and the pick it needs. A non-list value, a non-string entry, or an empty
   string is also rejected. Like `select`/`include_auto_branches`, the key is per-job
   and deliberately absent from `_DEFAULTS_ALLOWED_KEYS`, so putting it in
   `defaults.yaml` fails as an unknown key rather than being silently shared.
2. In `oldest_unreviewed_pr`, drop a PR before it becomes a candidate when it carries
   any configured label. Flatten labels with `auto_fix._label_names`, which already
   handles both the REST `[{"name": …}]` and GraphQL `{"nodes": [{"name": …}]}` shapes.
   Match case-insensitively (casefold): GitHub label identity is case-insensitive, and
   a silent no-match between `Release` and `release` is the failure this issue exists to
   prevent.
3. Filter before the per-PR `pr_review_bodies` probe, so a label-skipped PR costs no
   review-thread API call. The draft/bot filters, the 100-PR listing-limit check and the
   trusted-review predicate are unchanged. An empty/missing key means the label check
   does not run at all, so selection is unchanged.
4. With a non-empty skip list, a PR whose `labels` field cannot be interpreted (not a
   list, and not a mapping with a list under `nodes`) is a selector failure
   (`selector_failed`), never a silent pass. This follows the module's existing
   fail-closed rule: an unknown answer must not read as "not skipped" and waste the
   review the option was meant to avoid.
5. Log each label skip at info (`<job>: skipping #<n> (label <name>)`) so an operator
   can see why a PR was passed over. The selector still returns one target; no history
   schema changes.
6. Update the `deploy/jobs.d/fitted-pr-review.yaml` comments to document the key. The
   live Pi job file (`fitted-pr-review-5.yaml`) is operator config outside this repo and
   is updated after release, as the issue's log says.

## Acceptance criteria

1. [blocking] confidence: high — A PR carrying a skip label is never selected; when an
   older PR carries it, the next eligible PR is returned. Test:
   `test_oldest_unreviewed_pr_skips_labeled_prs_and_picks_the_next`
2. [blocking] confidence: high — When every open PR carries a skip label the selector
   returns no target, so the run records `skipped`/`no_target` and spawns nothing.
   Test: `test_oldest_unreviewed_pr_returns_no_target_when_only_labeled_prs_are_open`
3. [blocking] confidence: high — With the key absent or `[]`, selection is unchanged and
   a labeled PR remains eligible. Test:
   `test_oldest_unreviewed_pr_without_skip_labels_is_unchanged`
4. [blocking] confidence: high — Label matching is case-insensitive (`release` skips a
   PR labeled `Release`). Test: `test_pick_skip_labels_matching_is_case_insensitive`
5. [blocking] confidence: high — Config accepts the key only with
   `pick: oldest_unreviewed_pr`, rejects it for every other pick, and rejects malformed
   values; `defaults.yaml` rejects it as an unknown key. Test:
   `test_pick_skip_labels_config_validation`
6. [non-blocking] confidence: high — A label-skipped PR is filtered before the review
   probe, so it costs no `pr_review_bodies` call. Test:
   `test_a_label_skipped_pr_is_not_review_probed`

## Files touched

- `src/herdr_routines/config.py` — `pick_skip_labels` in `_JOB_ALLOWED_KEYS` and
  `_JOB_DEFAULTS`; field on `Job`; parsing/validation after `_build_pick` so the
  resolved selector is known. Not added to `_DEFAULTS_ALLOWED_KEYS`.
- `src/herdr_routines/target_selectors.py` — skip-label filtering and the info log in
  `oldest_unreviewed_pr`.
- `tests/test_target_selectors.py` — the five selector/config tests above; extend the
  local `_pr` helper with `labels` and reuse `FakeSelectorGh`.
- `deploy/jobs.d/fitted-pr-review.yaml` — document `pick_skip_labels` in the header
  comment (no live config change here).
- `docs/pipeline/runs/20261214T050000Z/spec.md` — this spec.
- `docs/process/issues/101-oldest-unreviewed-pr-skip-labels.md` — log the outcome and
  close it in the pipeline's bookkeeping stage, not stage 1.

Not in scope: `docs/plan-v1.md`, the `github_event` label matching (which stays
case-sensitive), selector behaviour for any other `pick`, and the Pi's live job files.

## Risks

- **The label is now load-bearing.** If the release PR lacks the label, or gains it after
  the selector runs, it is reviewed again; a normal PR mislabeled `release` is never
  reviewed. That is the intended opt-in tradeoff, but the required label has to be
  documented where the Pi job is configured.
- **Case-insensitive matching differs from `github_event`.** `_event_matches` compares
  labels exactly. This spec deliberately uses casefold for skip labels; unifying the two
  later must not silently change event matching.
- **Unreadable labels fail the run.** With `pick_skip_labels` set, a malformed `labels`
  payload raises `selector_failed` instead of guessing. Real `gh pr list --json labels`
  always returns the field (an empty list when unlabeled), so this should only fire on a
  fake or a gh regression — and a visible failure is preferable to silently reviewing a
  release PR.
- **Listing limit unchanged.** A repo with 100+ open PRs still fails the selector, even
  if many are label-skipped; this issue does not widen the listing. If that becomes
  real, filter or paginate in a separate change.
- **Deployment is manual.** Shipping the code does not change the Pi's behaviour until
  `pick_skip_labels: [release]` is added to its `fitted-pr-review-5.yaml` after the
  runner self-updates (the old runner would reject the unknown key).
