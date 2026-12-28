---
id: "129"
title: "A base gate whose worker keeps showing a quota marker is retried without end"
status: blocked
priority: low
area: reliability
gate: "A person opens it: found while building or reviewing issues 116 to 125, not scheduled yet"
---

## Description

`consecutive_base_gate_failures` ignores quota walls (issue [105](105-gated-outcomes-and-attempt-budget.md)),
and a wall is only text on a screen. So a `target: base` job whose worker always shows a marker gets a
new worker about once an hour for good. Issue [117](117-repeated-quota-walls-on-one-target.md) slowed
this down for PRs, events and review targets only.

## Design

The same rule for the job's one target: after `QUOTA_WALLS_IN_A_ROW` walls in a row that span more than
`QUOTA_USAGE_WINDOW`, one try a day. `quota_queue` finds a target by a field of the row, and the rows of
a base gate say `target: base`.

## Acceptance

- Through the tick: a base gate that always matches gets 8 workers an hour apart, then one a day.
- A run a person asked for starts a worker anyway.
- A worker that ends without a wall brings back the hourly tries.

## Log

- **2026-12-28**: found by the planner of issue 117. Read from the code.
