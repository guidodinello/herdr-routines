---
id: "100"
title: "Detect Zen's daily-cap notice as quota so jobs reach fallback_model"
status: done
priority: high
area: infra
---

## Description

On 2026-11-29 and 2026-11-30, three routine runs on the Pi ended `failed / blocked` instead of
`quota_exhausted`, so none of them retried on `fallback_model`:

- `fitted-pr-review-5-20261129T130000Z` (DeepSeek V4.1 Flash Free, at the first prompt)
- `fitted-pr-review-5-20261130T130000Z` (DeepSeek V4.1 Flash Free, at the first prompt)
- `fitted-pr-review-20261130T150000Z` (Big Pickle, after about 11 minutes of work)

Each tail shows a new Zen notice, `You've used today's free messages. They reset at <time>.`,
and none of the three default markers (`Free usage exceeded`, `Free usage limit reached`,
`Free limit reached`).

## Acceptance

- `You've used today's free messages` is a default failure marker in
  `runner.DEFAULT_FAILURE_MARKERS`.
- The real tail of `fitted-pr-review-5-20261129T130000Z` is the fixture
  `tests/fixtures/opencode2_screens/quota_zen_daily_free_messages_blocked.txt`. A `blocked`
  settle on it is `quota_exhausted`.
- The new marker matches none of the non-quota fixtures (401, 5xx, missing model, normal
  reply).

## Log

- **2026-11-30**: found while checking the Pi runs after the 11-27 quota fixes. The marker, the
  fixture and tests were added; the new tests fail without the marker.
