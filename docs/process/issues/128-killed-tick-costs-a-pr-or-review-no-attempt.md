---
id: "128"
title: "A PR or review worker that gets the tick killed uses up no attempt"
status: blocked
priority: medium
area: reliability
gate: "A person opens it: found while building or reviewing issues 116 to 125, not scheduled yet"
---

## Description

`max_attempts_per_target` counts a target's `done` and `failed` rows. A worker whose tick is killed
leaves neither, so a target whose worker kills the tick every time is started again without end. Issue
[125](125-polled-event-run-leaves-no-trace.md) fixed this for events. It is still so for:

- **PR jobs**: history says nothing about a PR before its worker starts.
- **Review targets**: the `running` row of a target names it, but `attempt_count_for_target` does not
  count it. The `stale_running_record` ending would count, but copies only the event of a run
  (`retry.dispatched_occurrence`), not its target.

## Design

The rule of issue 125: a `running` row that names the target is written just before each worker starts,
and counts as an attempt until the worker's own result, in the same run, takes its place. One function
counts for PRs, events and review targets.

## Acceptance

- Through the tick, for a PR and for a review target: a worker that kills every tick is started
  `max_attempts_per_target` times, then reported once.
- A run is killed during its second worker: the first target keeps its result, the second has used up
  one attempt.
- A quota wall still costs a PR nothing.

## Log

- **2026-12-28**: found by the planner of issue 125. Read from the code.
