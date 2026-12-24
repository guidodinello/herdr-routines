---
id: "121"
title: "An attempt that never started an agent uses up a fix attempt"
status: blocked
priority: low
area: runner
gate: "the owner decides whether such an attempt counts"
---

## Description

A `failed` row for a PR or an event uses up one of its fix attempts, also when the run failed
before any agent started (a repo that does not sync, a worktree that cannot be made, a missing
binary). After `max_attempts_per_target` such rows the PR or event is left alone, although nothing
ever tried to fix it. A review target is treated the other way: there only a run whose agent ran
counts (`reasons.uses_review_attempt`).

## Design

Undecided. The trade-off:

- **Keep counting it** (today): a fault that passes by itself can use up a PR's whole budget.
- **Stop counting it**: a permanent failure, such as a missing binary or a broken clone, then starts
  again at every run of the job (every 30 minutes for `babysit-prs`) without end, and reports each
  time. A change would need its own limit, or a way to report such a failure once.

The rule of each reason is `fix_attempt` in `reasons.py`.

## Acceptance

- The owner's decision is written here.
- If the rule changes: a permanent failure before the agent starts does not repeat without end.

## Log

- **2026-12-24**: found while doing issue [113](113-run-endings-module.md), which keeps both budgets
  as they were.
