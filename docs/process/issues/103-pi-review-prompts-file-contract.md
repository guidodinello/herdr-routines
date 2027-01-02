---
id: "103"
title: "Move the Pi's review job prompts to the review-file contract"
status: done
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
- **2026-12-27**: `fitted-pr-review-5.yaml` migrated by hand on the Pi (15:11): the prompt from
  `deploy/jobs.d/fitted-pr-review.yaml` plus `pick_skip_labels: [release]`. The five failed runs
  before it (12-23 to 12-27, fitted#1534 to #1538) each had the agent post its own review under
  the old prompt. The reviews are on the PRs, but no review file was written, so code failed
  them as `review_file_invalid`, as described above.
- **2026-12-29**: the first run on the new prompt wrote a valid review file (fitted#1562), but
  failed `review_post_not_attempted`. This was a second, separate cause: code read the PR's head
  with `gh pr view` including `statusCheckRollup`, and the Pi's fine-grained token cannot read
  checks on the private `fitted` repo (`Resource not accessible by personal access token`).
  Fixed by #380 the same day. fitted#1562 was merged without a review.
- **2027-01-01**: run `fitted-pr-review-5-20270101T011500Z` ended `done`, and code posted the
  review on fitted#1579 (`Found 0 blocking issue(s) and 1 non-blocking note(s).`, labels
  `reviewed` and `ready-to-merge`). The disabled `fitted-pr-review.yaml`, `-2` and `-4` still
  told the agent to post its own review, so they were migrated on the Pi too: the same prompt as
  `-5` and `pick_skip_labels: [release]`, with each file's old version kept as
  `.bak-2027-01-01`. They stay disabled. `herdr-routines validate` passes on the Pi (12 jobs).
  `better-yt-pr-review.yaml` and `herdr-pr-review.yaml` still have posting prompts, but they
  are disabled and do not list `review_posted`, so code does not post for them and they are not
  affected.
