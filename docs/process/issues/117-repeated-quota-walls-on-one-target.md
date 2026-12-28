---
id: "117"
title: "A target that keeps showing a quota marker is retried without end"
status: done
priority: low
area: reliability
---

## Description

Since issue [105](105-gated-outcomes-and-attempt-budget.md) a model quota wall costs a PR, an event or
a review target no attempt: an outage must not use up its budget. The wall is a text match on the
agent's screen, and the target's own content can match too, for example a PR that edits the marker
strings. If the worker also fails its settle gates, nothing ever counts, and the target gets a new
worker about once an hour for as long as it stays open.

What bounds it today: such a target goes to the back of the queue, the job waits 55 minutes after each
wall, and a message names the target and the marker once a day.

## Design

A hard cap would bring back the bug of issue 105: an outage longer than the cap would abandon the
target for good. Slow down instead. After 8 or more walls in a row that span more than five hours, a
target is tried once a day until a worker finishes on it without a wall.

Both limits are constants next to `QUOTA_WALL_MEMORY`, not `max_attempts_per_target`: review jobs
default to one attempt, so one ordinary wall would put a review off by a day. One five-hour usage
window must never do that, whatever the cron is. A gated job waits 55 minutes after a wall and meets at
most 6 in a window, but a review job has no such wait, so the number alone is not enough.

## Acceptance

- Through the tick: one PR that always matches gets 8 workers an hour apart, then one a day, also
  beside a PR that finishes on every run.
- A review job with a `*/20` cron that meets a wall of five hours tries its target on the first run
  after it.
- An outage of several days abandons no target: each is tried again within a day of its end.
- PRs, events and review targets follow the same rule.

## Log

- **2026-12-24**: an automated security review of the change for issue 105 pointed at the missing limit.
- **2026-12-28**: opened. The line about an outage said that the first run after it works on all
  targets, which a target in its once-a-day wait cannot do.
- **2026-12-28**: in progress, built by hand and not by the nightly pipeline.
- **2026-12-28**: done. `auto_fix.quota_queue` orders the targets and says which wait, for all four
  callers. Only `done` and `failed` rows about a target count: a wall adds one, any other ending starts
  again, including a `failed` from before a worker started. The daily wait is 23 h 55 min, one tick
  short of a day, so that an early timer does not skip one and each daily wall is still told. A run a
  person asked for (`run`, `/job`) holds nothing back. The queue order and its 24-hour memory stay as
  they were. No new history row, reason or config key: only the report of a review job and
  `review-scan` show `quota_wait` for a waiting target.
