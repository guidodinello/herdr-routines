---
id: "132"
title: "A busy checkout writes a row on every poll of an event job"
status: blocked
priority: low
area: reliability
gate: "A person opens it: found while building or reviewing issues 116 to 125, not scheduled yet"
---

## Description

A gated event job is polled on every tick. While something else holds its checkout, each poll that has a
new event ends as a `skipped` row with `checkout_busy`: one every five minutes. `_skip_dispatch` holds
back repeats only when it gets no `run_id`, because one that has a `running` row must be closed, and
`_dispatch_locked` passes the poll's `run_id` whether or not that row exists.

## Design

Pass the `run_id` only when the run has a `running` row to close.

## Acceptance

- Through the tick: a checkout that is busy for an hour gives one row, and the event gets its worker on
  the first poll after it.
- A run whose second worker finds the checkout busy is still closed.

## Log

- **2026-12-28**: found by the planner of issue 125. Read from the code.
