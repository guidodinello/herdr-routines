---
id: "121"
title: "An attempt that never started an agent uses up a fix attempt"
status: done
priority: low
area: runner
---

## Description

A `failed` row for a PR or an event uses up one of its fix attempts, also when the run failed
before any agent started (a repo that does not sync, a worktree that cannot be made, a missing
binary). After `max_attempts_per_target` such rows the PR or event is left alone, although nothing
ever tried to fix it. A review target is treated the other way: there only a run whose agent ran
counts (`reasons.uses_review_attempt`).

## Design

**The owner's decision (2026-12-28).** An attempt that never started an agent does not use up a fix
attempt of its PR or event. Failed launches get a limit of their own, so that a permanent fault does
not retry without end. Reaching the limit is told to a person, never silent.

A launch is free when herdr never reported the agent, and costs a fix attempt from the moment it did
(`agent_not_interactive` included). A row that cannot tell which of the two happened costs one. The rule
of each reason is `Rule.spends` in `reasons.py`.

After a failed launch that target waits 55 minutes and goes to the back of the queue. 24 in a row stop
it, with one row and one message. The wait turns the count into time, whatever the cadence: 24 launches
take at least 21 hours, a night and the working day after it. A row that says an agent started on the
target, or may have, begins the count again, and so does a gap of more than 8 days between two failed
launches. A PR's worker that is killed with the tick writes no such row until issue
[128](128-killed-tick-costs-a-pr-or-review-no-attempt.md). A run a person asked for ignores the wait and
the stop, so it is the way back.

Not the rule of issue [117](117-repeated-quota-walls-on-one-target.md): that one slows a target down and
never stops it, and it also serves review targets, which this decision does not cover. `launch_queue`
stands next to `quota_queue` with the same shape. One thing changed there: a failed launch no longer
starts the count of walls again, or a target that met walls and failed launches in turn would be tried
every hour without end.

[failure-reaping.md](../../failure-reaping.md) §3.2 describes the rule as built.

## Acceptance

Through the tick, for a PR and for an event:

- A launch that fails (clone, sync, report folder, worktree, pane, agent start) leaves the target all its
  fix attempts.
- After 24 failed launches in a row the target gets no more. One row and one message say so, naming the
  target, the last reason and what a person can do. Later ticks are quiet.
- A fault of 12 hours costs no target its place, at a run every 30 minutes and at a poll every 5, and is
  told once.
- A row that says an agent started on the target, or may have, begins the count again.
- A run a person asked for launches a stopped target, and once an agent started there the tick does too.
- A worker that was killed still uses up a fix attempt.

## Log

- **2026-12-24**: found while doing issue [113](113-run-endings-module.md), which keeps both budgets
  as they were.
- **2026-12-28**: the owner decided that such an attempt is free and that failed launches have a limit of
  their own. Built as above. PRs and events that failed launches had spent come back at the deploy, at
  most `max_workers_per_tick` at a time, and a spent target that comes back is reported again when its
  real attempts run out.
