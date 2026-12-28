---
id: "117"
title: "A target that keeps showing a quota marker is retried without end"
status: in-progress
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
target for good. Slow down instead. After `max_attempts_per_target` walls in a row, a target is tried
once a day until a worker finishes on it without a wall.

## Acceptance

- Through the tick: one PR that always matches gets `max_attempts_per_target` workers an hour apart,
  then one a day.
- An outage of several days abandons no target: each is tried again within a day of its end.
- PRs, events and review targets follow the same rule.

## Log

- **2026-12-24**: an automated security review of the change for issue 105 pointed at the missing limit.
- **2026-12-28**: opened. The line about an outage said that the first run after it works on all
  targets, which a target in its once-a-day wait cannot do.
- **2026-12-28**: in progress, built by hand and not by the nightly pipeline.
