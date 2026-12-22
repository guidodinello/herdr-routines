---
id: "103"
title: "Move the Pi's review job prompts to the review-file contract"
status: blocked
priority: high
area: deploy
gate: "Host-config edit on the Pi, not a code change in this repo"
---

## Description

Since PR #332 (issue [102](102-fallback-review-not-posted.md)), code posts the review of any job
that has `review_posted` in `verify` and picks its PR in code. A host prompt that still tells the
agent to post writes no review file, so every run that reviews a PR ends
`failed (review_file_invalid)`, even when the agent's own review landed. This starts with the
first Pi self-update after the merge (2026-12-22) and does not recover by itself.

The live Pi prompts were not inspected when this was filed.

## Acceptance

In `~/.config/herdr-routines/jobs.d/` on the Pi:

- `fitted-pr-review.yaml`, `fitted-pr-review-5.yaml` and any other job of that shape use the
  prompt contract from `deploy/jobs.d/fitted-pr-review.yaml`.
- `fitted-pr-review-5.yaml` sets `pick_skip_labels: [release]` (issue
  [101](101-oldest-unreviewed-pr-skip-labels.md)).
- `herdr-routines validate` passes, and the next run that picks a PR is recorded `done`.

## Log

- **2026-12-22**: filed after merging #331 and #332.
