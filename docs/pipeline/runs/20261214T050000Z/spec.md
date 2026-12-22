# Spec v2 — 20261214T050000Z — `oldest_unreviewed_pr` can skip PRs by label

Status: v2, stage 2 (review of v1). Implements
[issue 101](../../../process/issues/101-oldest-unreviewed-pr-skip-labels.md) only.
Background: `docs/plan-v1.md` describes the project, not this feature.
v1 → v2 changes are listed in [`## Changelog v1→v2`](#changelog-v1v2).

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

1. Add a per-job key `pick_skip_labels`: a YAML list of non-empty label names. The
   resolved `Job` field is `pick_skip_labels: tuple[str, ...] = ()`, the same shape as
   `select`, so existing `Job(...)` / `dataclasses.replace(...)` call sites and the
   `_pr` helpers keep working without the key. When present it requires the job's
   resolved `pick` to be exactly `oldest_unreviewed_pr`; any other pick (`null`,
   `my_open_prs`, the `kind: review` sugar, or a non-routine kind that does not run a
   selector) is a `ConfigError` naming the key and the pick it needs. A non-list value,
   a non-string entry, or an empty string is also rejected. Like
   `select`/`include_auto_branches`, the key is per-job and deliberately absent from
   `_DEFAULTS_ALLOWED_KEYS`, so putting it in `defaults.yaml` fails as an unknown key
   rather than being silently shared.
2. In `oldest_unreviewed_pr`, drop a PR before it becomes a candidate when it carries
   any configured label. The label payload is validated before it is flattened: a valid
   payload is a list, or a mapping with a list under `nodes`, and every entry is either
   a string or a mapping with a string `name`. Anything else is unreadable (§4), never
   silently dropped — `auto_fix._label_names` returns `[]` for garbage, so relying on
   it alone would read "cannot tell" as "not skipped". Once validated, flatten with
   `_label_names` and compare whole names case-insensitively (casefold): GitHub label
   identity is case-insensitive, and a silent no-match between `Release` and `release`
   is the failure this issue exists to prevent. Matching is by whole name, not a
   substring or glob (`release` does not skip `pre-release`).
3. Filter before the per-PR `pr_review_bodies` probe, so a label-skipped PR costs no
   review-thread API call. The draft/bot filters, the 100-PR listing-limit check and the
   trusted-review predicate are unchanged. An empty/missing key means the label check
   does not run at all, so selection is unchanged.
4. With a non-empty skip list, a PR whose `labels` field cannot be interpreted — the key
   is absent, the value is not a list and not a mapping with a list under `nodes`, or a
   list entry is neither a string nor a mapping with a string `name` — is a selector
   failure (`selector_failed`), never a silent pass. This follows the module's existing
   fail-closed rule: an unknown answer must not read as "not skipped" and waste the
   review the option was meant to avoid. It applies only to a PR that would otherwise
   be a candidate (valid number, not a draft, not a bot), so the cheap exclusions keep
   short-circuiting first; the error names `owner/repo#<n>` like the review-thread
   failure does.
5. Log each label skip at info, one line per skipped PR:
   `<job>: skipping #<n> (label <name>)`, where `<name>` is the PR's own spelling (the
   configured value may differ in case). An operator can see why a PR was passed over;
   no line is emitted when nothing is skipped. The selector still returns one target; no
   history schema changes.
6. Update the `deploy/jobs.d/fitted-pr-review.yaml` comments to document the key and its
   `oldest_unreviewed_pr` requirement. The example stays `enabled: false`. The live Pi
   job file (`fitted-pr-review-5.yaml`) is operator config outside this repo and is
   updated after release, as the issue's log says.

## Acceptance criteria

Classification: each item is **blocking** (run must not ship without it) or
**non-blocking** (valuable, ship with a follow-up note if it slips). Confidence: how
sure the spec is that the item is both correct and testable as written (high / medium /
low). Each item ends with the exact test that proves it.

1. **blocking / confidence: high** — A PR carrying a skip label is never selected; when
   an older PR carries it, the next eligible PR is returned. The test sets two
   configured labels and a PR carrying the second one, so "any configured label" is
   covered.
   Test: `test_oldest_unreviewed_pr_skips_labeled_prs_and_picks_the_next`
2. **blocking / confidence: high** — When every open PR carries a skip label the
   selector returns no target, so the run records `skipped`/`no_target` and spawns
   nothing (through `run_tick`: the terminal record is asserted and the
   `RecordingClient` records no spawn).
   Test: `test_oldest_unreviewed_pr_returns_no_target_when_only_labeled_prs_are_open`
3. **blocking / confidence: high** — With the key absent or `[]`, selection is unchanged
   and a labeled PR remains eligible.
   Test: `test_oldest_unreviewed_pr_without_skip_labels_is_unchanged`
4. **blocking / confidence: high** — Label matching is case-insensitive in both
   directions (`release` skips a PR labeled `Release`, `Release` skips one labeled
   `release`) and whole-name only (`release` does not skip a PR labeled `pre-release`).
   Test: `test_pick_skip_labels_matching_is_case_insensitive`
5. **blocking / confidence: high** — With a non-empty skip list, an unreadable `labels`
   payload fails the selector as `selector_failed` instead of reading as "no labels":
   the key missing, `null`, a string, a mapping without a list under `nodes`, and a list
   containing an entry that is neither a string nor a mapping with a string `name`.
   Drafts and bots are still excluded before the label check, so they never need a
   readable payload.
   Test: `test_oldest_unreviewed_pr_fails_closed_on_unreadable_labels`
6. **blocking / confidence: high** — Config accepts the key with
   `pick: oldest_unreviewed_pr` (explicit or inherited from `defaults.yaml`), rejects it
   with a `ConfigError` naming the key and the required pick for every other resolved
   pick (an explicit `null`, `my_open_prs`, `kind: review`'s sugar, a `kind: gated` job
   whose `pick` is ignored), and rejects it in `defaults.yaml` as an unknown key.
   Test: `test_pick_skip_labels_config_validation`
7. **blocking / confidence: high** — Malformed values are rejected: a non-list
   (`pick_skip_labels: release`), a non-string entry (`[7]`), and an empty entry
   (`[""]`).
   Test: `test_pick_skip_labels_rejects_malformed_values`
8. **non-blocking / confidence: high** — A label-skipped PR is filtered before the
   review probe, so it costs no `pr_review_bodies` call, while the next eligible PR is
   still probed.
   Test: `test_a_label_skipped_pr_is_not_review_probed`
9. **non-blocking / confidence: medium** — Each skipped PR logs exactly one info line
   containing the job name, `#<n>` and the PR's own label spelling, and an unskipped
   selection logs none.
   Test: `test_label_skip_logs_one_info_line_per_pr`
10. **non-blocking / confidence: medium** — `deploy/jobs.d/fitted-pr-review.yaml`
    documents `pick_skip_labels` (including that it needs `pick: oldest_unreviewed_pr`)
    and remains `enabled: false`; the live-config keys are otherwise unchanged.
    Test: `test_fitted_review_example_documents_pick_skip_labels`
11. **non-blocking / confidence: medium** — With the option set, the pre-existing
    selector rules still hold: drafts, bot/App logins, trusted reviews and Copilot quota
    notices, unsorted input and the empty listing all behave as before.
    Test: `test_oldest_unreviewed_pr_selection_rules`

## Changelog v1→v2

- Retitled the document **v2**, updated the status line, and added the classification
  preamble that defines **blocking**/**non-blocking** and the `confidence:` tiers.
- Added criteria for three Approach steps that v1 left unverified: fail-closed on an
  unreadable `labels` payload (Approach §4, criterion 5), the per-skip info log
  (Approach §5, criterion 9), and the deploy-example documentation (Approach §6,
  criterion 10).
- Fixed an internal contradiction in v1: §2 said flatten with `_label_names`, but that
  helper silently returns `[]` for garbage, so v1's §4 fail-closed rule held only for
  the container shape. §2/§4 now validate every entry too, and criterion 5 pins it.
  This matters because a malformed entry would otherwise read as "not labeled" and
  review the release PR the option exists to avoid.
- Tightened case-insensitivity (criterion 4): matching is whole-name as well as
  casefolded, so `pre-release` is not skipped by `release`. v1 left the matching rule
  implicit.
- Split v1 criterion 5's combined config check into criterion 6 (allowed/rejected picks
  and `defaults.yaml`) and criterion 7 (malformed values), so a failure names one
  behaviour. Kept v1's test names for the behaviours it already pinned: criteria 1, 2,
  3, 4, 6 and 8 use the v1 names verbatim.
- Added criterion 11, anchored to the existing
  `test_oldest_unreviewed_pr_selection_rules`, to prove the new filter leaves the
  draft/bot/trusted-review/limit rules untouched.
- Specified the resolved field type and default (`tuple[str, ...] = ()`) in Approach §1
  so existing `Job(...)`/`replace(...)` call sites keep compiling; v1 only said "field
  on `Job`".
- Specified the log line's label source (the PR's own spelling) and that a skip is
  logged once per PR.
- No change to Problem or scope. Files touched keeps the same five paths; the test
  count is now ten new tests in `tests/test_target_selectors.py` (items 1–10) plus the
  existing item 11.

## Files touched

- `src/herdr_routines/config.py` — `pick_skip_labels` in `_JOB_ALLOWED_KEYS` and
  `_JOB_DEFAULTS` (default `()`); field on `Job` with default `()`;
  parsing/validation after `_build_pick` so the resolved selector is known. Not added to
  `_DEFAULTS_ALLOWED_KEYS`.
- `src/herdr_routines/target_selectors.py` — label-payload validation, skip-label
  filtering and the info log in `oldest_unreviewed_pr`.
- `tests/test_target_selectors.py` — the ten new tests above (items 1–10); extend the
  local `_pr` helper with `labels` (defaulting to `[]`) and reuse `FakeSelectorGh` and
  `RecordingClient`.
- `deploy/jobs.d/fitted-pr-review.yaml` — document `pick_skip_labels` in the header
  comment (no live config change here).
- `docs/pipeline/runs/20261214T050000Z/spec.md` — this spec.
- `docs/process/issues/101-oldest-unreviewed-pr-skip-labels.md` — log the outcome and
  close it in the pipeline's bookkeeping stage, not stage 1.

Not in scope: `docs/plan-v1.md`, the `github_event` label matching (which stays
case-sensitive and exact), selector behaviour for any other `pick`, and the Pi's live
job files.

## Risks

- **The label is now load-bearing.** If the release PR lacks the label, or gains it after
  the selector runs, it is reviewed again; a normal PR mislabeled `release` is never
  reviewed. That is the intended opt-in tradeoff, but the required label has to be
  documented where the Pi job is configured.
- **Whole-name matching is deliberate.** `release` does not skip `pre-release`; a repo
  that uses prefixed label families must list each name. Substring matching would skip
  PRs the operator never named.
- **Case-insensitive matching differs from `github_event`.** `_event_matches` compares
  labels exactly. This spec deliberately uses casefold for skip labels; unifying the two
  later must not silently change event matching.
- **Unreadable labels fail the run.** With `pick_skip_labels` set, an absent or
  malformed `labels` payload raises `selector_failed` instead of guessing. Real
  `gh pr list --json labels` always returns the field (an empty list when unlabeled), so
  this should only fire on a fake or a gh regression — and a visible failure is
  preferable to silently reviewing a release PR. Test fakes must supply `labels: []`
  (the extended `_pr` does).
- **Listing limit unchanged.** A repo with 100+ open PRs still fails the selector, even
  if many are label-skipped; this issue does not widen the listing. If that becomes
  real, filter or paginate in a separate change.
- **Deployment is manual.** Shipping the code does not change the Pi's behaviour until
  `pick_skip_labels: [release]` is added to its `fitted-pr-review-5.yaml` after the
  runner self-updates (the old runner would reject the unknown key).
