---
id: "131"
title: "An event worker can lose its tree or be credited with another's report"
status: blocked
priority: low
area: reliability
gate: "A person opens it: found while building or reviewing issues 116 to 125, not scheduled yet"
---

## Description

Four gaps around the worker of an event. The first two need an event without a branch, such as a new
issue:

1. **Two jobs share a tree.** It is named `event-<event id>`, without the job. Two jobs on one clone that
   take the same issue use the same tree, and the job lock does not stop one from deleting it while the
   worker of the other runs.
2. **The message promises what the next attempt breaks.** When a worker leaves edits, it says "rescue or
   discard by hand", but the next attempt makes the tree again and the edits are gone.
3. **No look at a live agent.** After a killed tick, the PR flow asks `_pr_worker_is_live` before it
   starts another worker. The event flow does not.
4. **A report of an earlier pass counts.** `run <event job> --run-id X` twice gives both passes the same
   report path, and the event flow does not move the old report away, as the PR flow does. A second
   worker that wrote nothing is recorded with `report_written: true`.

## Design

- The name of the tree also has the job.
- The message says when the next attempt will delete the edits. Only the last attempt asks for a rescue.
- The event flow takes both guards of the PR flow, from one place.

## Acceptance

- Two jobs that take the same issue work in two trees.
- The message about edits is true for the first attempt and for the last.
- With the old agent still live, no second worker starts, and no attempt is used up.
- A second pass with the same `run_id` whose worker writes nothing is not recorded as having a report.

## Log

- **2026-12-28**: found by the planner of issue 125 and the coder and review of issue 119. Read from the code.
