---
id: "142"
title: "A review that can never start is launched on every run"
status: blocked
priority: low
area: reliability
gate: "A person opens it: found while building or reviewing issue 121, not scheduled yet"
---

## Description

A review target whose launch fails uses up no attempt, and nothing else bounds it. A permanent fault is met
again on every run, and every run sends a message. PRs and events got a wait and a limit in issue
[121](121-attempts-that-never-started-an-agent.md); review targets did not.

Besides, a review whose worktree cannot be made is recorded as `worktree_failed`, which
`reasons.failed_to_launch` does not know. Such a target keeps its place at the front of the queue, and
with a small `max_targets_per_run` it can hold back one that hit a quota wall until that wall is a day
old.

## Design

Pass review targets through `auto_fix.launch_queue` as well, with `target_key`. Give `worktree_failed` the
rule of a failed launch, after checking who else writes it.

## Acceptance

- Through the tick: a review whose agent never starts stops at the limit, with one message.
- A review whose worktree can never be made does not hold back the others.

## Log

- **2026-12-28**: found by the planner and the coder of issue 121. Read from the code.
