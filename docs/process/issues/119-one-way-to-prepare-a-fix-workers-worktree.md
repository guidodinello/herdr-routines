---
id: "119"
title: "PR and event workers prepare their worktree in two copies of the same code"
status: in-progress
priority: low
area: runner
---

## Description

`gated_pr_flow._dispatch_fix_worker` and `gated_event_flow._dispatch_event_worker` begin with the
same steps: bring the checkout up to date, create the report directory, find an existing worktree of
the branch, refuse it when it has uncommitted changes, otherwise create one. Issue
[109](109-agent-run-module.md) moved what comes after, running the agent, into one module and left
this half alone. `gated_base_flow` and the audit fix worker have a shorter version of it.

The copies already differ: an event without a branch gets a checkout of the base, and its worktree is
removed and created again on every attempt, uncommitted changes included.

## Design

One function that takes a branch (or none) and returns a worktree or the reason there is none.

## Acceptance

- The steps are written once, and the flows only say which branch they need.
- The refusal of a dirty worktree covers an event without a branch too, or the issue's log says why
  not.

## Log

- **2026-12-24**: found by the planner of issue [109](109-agent-run-module.md).
- **2026-12-28**: opened, both gates are in `main`.
- **2026-12-28**: in progress, built by hand and not by the nightly pipeline.
