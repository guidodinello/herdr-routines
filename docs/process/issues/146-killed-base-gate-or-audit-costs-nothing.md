---
id: "146"
title: "A base gate or audit that gets the tick killed uses up nothing"
status: blocked
priority: medium
area: reliability
gate: "A person opens it: found while building or reviewing issues 128 and 135, not scheduled yet"
---

## Description

Issue [128](128-killed-tick-costs-a-pr-or-review-no-attempt.md) made a killed worker cost its PR or review
an attempt. Two kinds of job are still started again without end when their agent gets the tick killed. Each
kill sends one message about a stale run.

- **`target: base`**: a kill leaves no row with a `gate_branch`, so `auto_fix.consecutive_base_gate_failures`
  does not count it.
- **Audits**: a kill in the fix worker does use up the findings' attempts, since the ledger is written first.
  A kill in the audit agent uses up nothing. Routines with `pick: oldest_unreviewed_pr` have no budget at all.

## Design

For the base gate, the rule of issue 128: a `running` row that names the gate branch, written just before the
worker starts, counts until the worker's own result takes its place. Build it with issues
[129](129-base-gate-quota-wall-loop.md) and [140](140-base-gate-counts-launches-that-started-no-agent.md),
which change the same count. An audit runs at its cron's pace, once a day or less: say in the plan whether it
needs a limit.

## Acceptance

- Through the tick: a base gate worker that kills every tick is started `max_attempts_per_target` times, then
  a person is told once.
- The issue says what an audit agent that kills every tick does.

## Log

- **2026-12-28**: found by the planner of issue 128. Read from the code.
