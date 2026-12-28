---
id: "140"
title: "A base gate counts launches that started no agent as attempts"
status: blocked
priority: low
area: reliability
gate: "A person opens it: found while building or reviewing issue 121, not scheduled yet"
---

## Description

For a job with `target: base`, a run whose worktree, report folder or agent start failed uses up one of
the attempts (`auto_fix.consecutive_base_gate_failures`), because its row names the gate branch. A clone
or a sync that failed does not. After `max_attempts_per_target` such runs no fix worker starts until the
gate passes by itself, although nobody tried to fix it. Issue
[121](121-attempts-that-never-started-an-agent.md) settled this for PRs and events only.

## Design

A row that `reasons.failed_to_launch` recognises does not count. It then needs the limit and the wait of
`auto_fix.launch_queue`, or a permanent fault starts a launch on every run. Build it together with issue
[129](129-base-gate-quota-wall-loop.md), which needs the same kind of bound.

## Acceptance

- Through the tick: launches that start no agent leave the attempts of the base gate as they were.
- A permanent fault stops, and one message says so.

## Log

- **2026-12-28**: found by the planner of issue 121. Read from the code.
