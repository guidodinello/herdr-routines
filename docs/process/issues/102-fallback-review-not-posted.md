---
id: "102"
title: "Routine review jobs: post the fallback model's review from code, as 098 does for stage 6"
status: done
priority: medium
area: runner
---

## Description

When a `fitted-pr-review` job's primary model hits Zen's quota, its `fallback_model`
(`nvidia/poolside/laguna-xs-2.1`) reruns the review, and that run sometimes ends without
posting one. The `review_posted` verify gate (issue 071) catches it, so the run is recorded
`failed (verify_failed:review_posted)`, not `done`. But the PR is left in a worse state than
before the run.

Pi evidence, 2026-11-30 → 2026-12-13 (read-only, `history.jsonl` and the reports dir):

- 8 fallback runs: 5 `done`, 2 `verify_failed:review_posted`, 1 `no_report`.
- Both `review_posted` failures are on `guidodinello/fitted#1448`, a release PR, on
  2026-12-11: `fitted-pr-review-5-fallback-20261211T130034Z` and
  `fitted-pr-review-fallback-20261211T150036Z`. The 15:00 run's screen shows the agent
  adding and then swapping the `pending-review` label to `reviewed`, writing its report
  ("no issues found"), and never posting a review. The 13:00 run's screen was not
  inspected.
- The job's prompt already says "Post the review even when you found nothing ... A run that
  posts nothing is a failed run". The weak model skipped it anyway, on the clean path.
- The `no_report` is `fitted-pr-review-fallback-20261208T150027Z` (2439 s, status `done`,
  no report written).
- #1448 had a COMMENTED review from `guidodinello` at 2026-12-12T13:20Z and was merged. That
  review came from `fitted-pr-review-5-fallback-20261212T130034Z` (`done`, `review_posted`
  passed), the same fallback model succeeding on the next day's run. Issue
  [101](101-oldest-unreviewed-pr-skip-labels.md) covers the other half of #1448's three
  review runs: a release PR should not be reviewed at all.

The same fallback model failed the same way on the pipeline: issue 098 records it building
the `gh api .../reviews` call by hand, mistyping the head SHA twice and then looping. 098
fixed it for stage 6 only: "`babysit-prs` and `fitted-pr-review` still post through [the
skill]. Only the pipeline prompt overrides step 8." This issue is the routine-job half.

## Design

Model fix: [098](098-stage-6-review-posted-by-code.md). The agent does the judgment (the
review), code does the mechanical part (building and posting the API call, then the label).

- The agent writes its review to a file instead of posting; code validates it, posts it
  with `commit_id` from `gh pr view`'s `headRefOid`, retries once with inline comments
  folded into the body on a 422, and only then swaps `pending-review` to `reviewed`. A
  clean review ("no issues found") is posted like any other.
- That makes `review_posted` true by construction, so a model that skips the post cannot
  leave a `reviewed` label behind with no review.

Unknowns to settle in the plan, not guessed here:

- Where 098's file-and-post code lives so a routine job can reuse it (it is wired into
  the pipeline's stage 6 today).
- How a routine review job's prompt overrides the `code-review` skill's step 8. The job
  prompt lives in host config (`~/.config/herdr-routines/jobs.d/`, not in git), so the
  deploy has a host-config step.
- Whether `oldest_unreviewed_pr` would skip a PR that carries `reviewed` but has no review
  (not checked), which decides how much the 12-11 label swap mattered.

## Acceptance

- A routine review job whose agent writes a valid review file gets one review posted by
  code, including a clean one, and the `reviewed` label is added only after the post
  succeeds.
- A missing or invalid review file, or a failed post, fails the run with a clear reason
  and changes no label.
- A fallback-model run no longer ends `verify_failed:review_posted` for a review it
  finished; a unit test pins that with the 12-11 shape (report written, nothing posted).
- The host-config prompt change, if any, is listed in the PR for the Pi deploy.
- `scripts/ci-check.sh` is green.

## Log

- **2026-12-13**: filed from the check in PR #326 (issues 091/099 close-out). Not part of
  the quota markers: detection worked (`quota_exhausted` in about 38 s on 12-11 and 12-12).
- **2026-12-22**: PR #332 review fixes. Code removes `pending-review` with the post, but never
  adds `ready-to-merge` on a clean review: that label approves the merge, and "0 findings" from
  one unattended model is not enough for it. A PR that code could not read before posting
  fails `review_post_not_attempted`, which does not use up the target's attempt. Only a 422 is
  retried with the comments folded in, so a timeout cannot post twice.
