# Spec v2 — 20261129T050000Z — Stage 6 writes its review to a file; code posts it

Status: v2, stage-2 review complete. Implements
[issue 098](../../../process/issues/098-stage-6-review-posted-by-code.md) only.
Background: `docs/plan-v1.md` describes the project, not this feature.
v1 is in this file's git history; `## Changelog v1→v2` at the bottom records what the
review changed and why.

## Problem

Run `20261128T050000Z` finished `gate_6_failed` even though stage 6 had reviewed PR #315
and found nothing. deepseek hit Zen's 429; the fallback
`nvidia/poolside/laguna-xs-2.1` (session `ses_ddf5dec91ffegVTFala4p9yoIq`) did the
review, then failed all three posts with `422 … $commitOID … invalid value`: first a
quoted heredoc left the literal `HEAD_SHA_PLACEHOLDER`, then two hand-typed SHAs each
lost their last hex character (39 instead of 40). It printed "Let me try a different
approach:" ~190 times and ended with the review only in chat, so gate 6 found no posted
review and the run failed.

The failure is mechanical, not judgment. Building the `gh api …/reviews` payload —
especially the head SHA — is unsafe to leave to a small fallback model. The reviewing
stays with the agent; the posting belongs in code.

The issue's log records that the offline work already landed in `b907f02` (PR #316),
with fakes covering the logic, but `RealGhClient.pr_review_create` (JSON on stdin via
`--input -`) has not posted a real review. Issue 098 is therefore still `open`: the
remaining acceptance is a live stage 6 that posts through this path, plus any defect
that run exposes. This spec plans that contract and its verification; it does not
re-implement an unrelated feature or widen issue 098's scope.

## Review findings (v2)

1. **The contract already exists; v2 pins it rather than re-implementing it.** #316
   landed the stage-6 prompt override, review-file validation and posting in
   `pipeline_run.py`, `pr_review_create` on `GhClient`/`RealGhClient`, and fake-backed
   tests. v1's Approach and Files touched remain accurate, but its "This run's job"
   paragraph is process prose: no clause is a mechanical check. v2 turns each clause
   into one criterion with one exact test name, so stages 3-4 change a file only if a
   named test fails.
2. **The real `gh` post is still unverified offline.** Fakes prove the logic, not that
   `gh api …/reviews --input -` accepts the nested `comments` array. v2 keeps issue 098
   open: the first live stage 6 post, not this spec review, is the evidence.
3. **Gate 6 and the shared skill stay out of scope.** The `reviewed` label and
   `### Code review` header are coupling points, not gate changes; the gates and the
   `babysit-prs`/`fitted-pr-review` posting paths are untouched.

## Approach

1. **Agent writes, code posts.** Stage 6 follows the shared `code-review` skill through
   step 7. The pipeline prompt overrides step 8: no `gh` post, no label change. It
   writes `$REVIEW_FILE` to `pipeline-review.json` beside `state.json` in the run's
   worktree with the file-writing tool (not a heredoc), as
   `{"body": str, "comments": [{"path": str, "line": int, "body": str}]}`. The body
   carries the skill's `Found N blocking issue(s) …` summary even when N and M are 0;
   verified findings with an anchor go in `comments`, unanchored findings go in `body`
   with their tier tag.
2. **Stale files cannot be reposted.** Code deletes `$REVIEW_FILE` immediately before
   starting stage 6, so a resumed attempt never posts an earlier attempt's review.
   The file is gitignored like `state.json` and stage 6 is never swept.
3. **Validate before posting.** After the stage settles, code parses the file and
   rejects a missing/unreadable file, a non-object JSON value, a body without the
   summary phrase gate 6 accepts, or a malformed comment (path/line/body). Missing
   `### Code review` is added by code: the `oldest_unreviewed_pr` selector uses that
   header to tell a review from a comment.
4. **Post from `gh pr view` data.** Code reads `headRefOid` from `gh pr view`, checks it
   is a 40-hex SHA, and posts exactly one `COMMENT` review through
   `GhClient.pr_review_create` with the JSON payload on stdin (`--input -`), so inline
   comments are structured objects and the SHA is never hand-typed.
5. **One narrow retry.** If a post with inline comments fails (e.g. a line outside the
   diff 422s the whole review), retry once with those comments folded into the body as
   ``- `path:line`: body`` items and no inline comments. Gate 6 accepts tier tags
   anywhere in a body, so the folded review still proves the tier structure. A post
   with no comments, or a failed folded retry, does not get another attempt.
6. **Failure and report semantics.** A missing/unparsable/invalid file aborts the stage
   as `review_file_invalid`; a review that cannot be posted (including an unreadable
   SHA) aborts as `review_post_failed`. Nothing empty is posted. After a successful
   post, code adds the `reviewed` label — never `ready-to-merge`, which stage 7 owns —
   and a failed label add is a report note, not a failed run, because the review is
   already on the PR. Degraded posts (folded comments, missing label) also become
   report notes.
7. **Scope boundary.** The shared `code-review` skill is unchanged; `babysit-prs` and
   `fitted-pr-review` keep posting through it. Only the pipeline's stage-6 prompt
   overrides step 8. Gate 6 is unchanged: it keeps accepting the skill's summary phrase
   on the posted review body or inline comments.
8. **This run's job.** Treat #316 as the existing implementation: stage 2 pins the
   contract with acceptance criteria, stages 3-4 add or repair tests/code only where the
   contract is not actually met, stage 5 runs CI, and stage 6 supplies the first live
   post. Do not claim issue 098 is validated before a real review lands on the PR.

## Files touched

Already changed by #316; re-open only to verify or repair a concrete gap:

- `docs/pipeline/stages/stage-6.md` — step-8 override: write `$REVIEW_FILE` instead of
  posting or labelling.
- `src/herdr_routines/pipeline_run.py` — `$REVIEW_FILE` env var, stale-file deletion,
  review validation, header insertion, fold-back retry, `reviewed` label, the two abort
  reasons and report notes.
- `src/herdr_routines/auto_fix.py` — `GhClient.pr_review_create` protocol method and
  `RealGhClient.pr_review_create` JSON-on-stdin implementation.
- `.gitignore` — ignore `pipeline-review.json`.
- `tests/test_pipeline_run.py`, `tests/test_auto_fix.py` and fake `GhClient` classes in
  other test modules — exercise the review file, both abort paths, the folded retry,
  label/header behaviour, and the real payload shape.
- `docs/process/issues/098-stage-6-review-posted-by-code.md` — log the live post and
  close the issue once stage 6 proves it; leave frontmatter to the pipeline's bookkeeping.

New in this run:

- `docs/pipeline/runs/20261129T050000Z/spec.md` — this spec (v1 in git history; v2 adds
  acceptance criteria in the same per-run path).

Not in scope: `docs/plan-v1.md`, the shared `code-review` skill, `babysit-prs`,
`fitted-pr-review`, gate 6's rules, or a rewrite of the root-level `spec.md` (G-15).

## Risks

- **The real `gh` path is unverified.** Fakes prove the logic but not that
  `--input -` with a nested `comments` array posts successfully through `gh api`. Only
  a live stage 6 can validate it, which is why issue 098 stays open until then.
- **A crash after the post can double-post.** If the run dies between the successful
  review and committing `current_stage`, a resume deletes the review file and stage 6
  writes a new one; code then posts a second review. The stale-file deletion protects
  against old *files*, not against a completed post. Watch for this in the live run and
  record it rather than assuming idempotence.
- **Inline anchors are model-supplied.** Wrong line numbers 422 the whole review, and
  comment permalinks still use the model's SHA; a wrong permalink only breaks a link,
  never the post. The single fold-back retry covers the 422; it sacrifices inline
  placement but keeps the tier tags gate 6 reads.
- **Validation must not post garbage.** A file without the summary, or with a malformed
  comment, has to abort before any `gh` call. An empty review in chat is not acceptable
  evidence for gate 6.
- **Selector/label coupling.** Without `### Code review`, `oldest_unreviewed_pr` reads
  the post as a comment; without `reviewed` (and before stage 7 adds
  `ready-to-merge`), `babysit-prs` reads the PR as unreviewed. Header insertion is
  automatic, but a failed label add is only a note — accept that residual rather than
  failing an already-posted review.
- **Implementation already exists.** Stages 2-4 must not churn the code or duplicate
  #316's tests. Change a file only when a named test or the live run shows the contract
  above is unmet; otherwise the spec's job is to pin and verify it.

## Acceptance criteria

Every item is `[blocking]` (must ship) or `[non-blocking]` (ship with a note if it
slips), carries a `confidence:` tier, and ends with exactly one test name. Every name
below already exists under `tests/` from #316; stages 3-4 add or repair a test only
where one of these fails. The live post through `RealGhClient` remains stage 6's
evidence, not an offline criterion.

1. [blocking] confidence: high — The stage-6 prompt overrides step 8: the agent writes `$REVIEW_FILE` as JSON beside `state.json` with the skill's summary and tier-tagged findings; code posts exactly one `COMMENT` review with `commit_id` from `gh pr view`'s `headRefOid` and structured inline comments, and gate 6 passes. Test: test_stage_6_review_is_posted_by_code_on_the_pr_head
2. [blocking] confidence: high — Code inserts `### Code review` at the top of the posted body when the agent left it out, so `oldest_unreviewed_pr` reads the post as a review. Test: test_stage_6_review_gets_the_review_header_when_the_agent_left_it_out
3. [blocking] confidence: high — A missing, unreadable or non-object review file, a body without the summary phrase gate 6 accepts, or a comment without path/line/body aborts as `review_file_invalid` and posts nothing. Test: test_an_invalid_review_file_fails_the_run_and_posts_nothing
4. [blocking] confidence: high — A leftover review file from an earlier attempt is deleted before stage 6 starts, so a resumed run never reposts it. Test: test_a_review_file_from_an_earlier_attempt_is_never_posted
5. [blocking] confidence: high — A rejected post with inline comments retries exactly once with those comments folded into the body as `path:line` items, their tier tags intact and a report note added. Test: test_a_rejected_inline_review_is_posted_again_with_the_comments_in_the_body
6. [blocking] confidence: high — A failed post with no comments, or a failed folded retry, aborts as `review_post_failed` and makes no further attempt. Test: test_a_review_that_cannot_be_posted_fails_the_run
7. [blocking] confidence: medium — After a successful post code adds `reviewed` and never `ready-to-merge`; a failed label add is only a report note, not a failed run. Test: test_a_label_failure_after_the_review_is_posted_is_a_note_not_a_failure
8. [non-blocking] confidence: medium — Gate 6 is unchanged and still accepts a clean zero-findings review body produced through the file path on the summary phrase alone. Test: test_gate6_passes_zero_findings_review

`scripts/ci-check.sh` remains the stage-5 gate, not a pytest criterion.

## Review

- blocking: 1-7 — the write/post split, header and stale-file guards, validation and
  both abort reasons, the single fold-back retry, and the label/note semantics.
- non-blocking: 8 — gate 6's unchanged clean-review contract. The live `gh` post is
  logged in issue 098, not claimed here.
- confidence: high — 1-6 are deterministic through the fake Herdr/gh clients and the
  real git fixture; the posted payload and report are directly inspectable.
- confidence: medium — 7 depends on the label-failure path and 8 on an existing gate
  test rather than on this run's live post.
- confidence: low — none asserted offline. The unverified real `gh --input -` path is
  tracked in issue 098 and is the risk a live stage 6 must retire.

## Changelog v1→v2

- Retitled the document v2 and marked the stage-2 review complete. v1 stays in git
  history; the Problem, Approach, Files touched and Risks sections are kept intact.
- Added `## Review findings (v2)`: the #316 implementation already satisfies v1's
  mechanical contract, the real `gh` post is still unverified, and the gate/skill
  boundary is unchanged.
- Added `## Acceptance criteria` with 8 numbered items. Each is `[blocking]` or
  `[non-blocking]`, carries `confidence:`, and ends with one test name that already
  exists under `tests/`, so no criterion depends on a test stages 3-4 have yet to write.
- Split v1's Approach steps 1-6 into independently failing criteria: posting on the PR
  head (1), header insertion (2), validation (3), stale-file deletion (4), the single
  folded retry (5), the post-failure abort (6), and the label/note split (7).
- Kept gate 6 and the scope boundary as a non-blocking criterion (8) instead of
  widening this run to the shared skill or the other posting paths.
- Added `## Review` to restate the tier and confidence split, and recorded that the
  live post — not this spec — closes issue 098.
- No code, test, issue or gate file is changed by this v2: only this spec is edited and
  committed.
