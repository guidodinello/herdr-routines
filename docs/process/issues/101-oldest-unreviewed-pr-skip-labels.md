---
id: "101"
title: "Let oldest_unreviewed_pr skip PRs by label, so release PRs aren't code-reviewed"
status: open
priority: medium
area: routines
---

## Description

The `oldest_unreviewed_pr` selector skips only drafts and bot-authored PRs. In
guidodinello/fitted, a release PR (`development` → `main`, label `release`) bundles PRs that
were each reviewed already, so reviewing it again costs a lot and finds nothing new.

On the Pi, release PR guidodinello/fitted#1448 (12 commits) took three review runs:

- `fitted-pr-review-5-20261211T130000Z` and `fitted-pr-review-20261211T150000Z`: both hit the
  free quota, and both fallback runs (`laguna-xs-2.1`, 80% of its context) ended
  `verify_failed:review_posted`. One fallback report says the review "would be posted".
- `fitted-pr-review-5-20261212T130000Z`: the fallback finally posted a review.

The selector's PR listing already fetches `labels`, so this needs no new gh field.

## Acceptance

- A job with `pick: oldest_unreviewed_pr` can set a list of labels to skip (e.g.
  `pick_skip_labels: [release]`). A PR carrying any of them is never selected; the next eligible
  PR is.
- Without the option, selection is unchanged.
- The option is rejected at config load for any other `pick`.
- Tests: a skipped-label PR older than an eligible one returns the eligible one; only
  skipped-label PRs open returns no target.

## Log

- **2026-12-13**: filed from the raspberrypi repo's review-job diagnosis (Pi
  `troubleshooting-log.md`). Once it ships, add `pick_skip_labels: [release]` to
  `fitted-pr-review-5.yaml` on the Pi.
