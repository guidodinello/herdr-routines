---
id: "152"
title: "`run --run-id` after a kill can give an attempt back"
status: blocked
priority: low
area: runner
gate: "A person opens it: found while building or reviewing issues 128 and 135, not scheduled yet"
---

## Description

A killed worker's `running` row counts as an attempt until a result with the same `run_id` takes its place.
`run <job> --run-id X`, after a kill of run X, uses that id again. If this second launch fails before it writes
a `running` row of its own, for example because no worktree can be made, its `failed` row takes the place of the
killed worker's row, and the attempt is given back. It holds for events, PRs and review targets
(`auto_fix._attempt_rows`).

## Design

A result takes the place of a `running` row only if no launch of the same run lies between the two. Build it
only if it stays one condition: it needs a person, a kill and a failed launch.

## Acceptance

- Through `run --run-id`: the attempt of a killed worker is still counted after a launch that fails early.

## Log

- **2026-12-28**: found by the planner of issue 128. Read from the code.
