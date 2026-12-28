---
id: "119"
title: "PR and event workers prepare their worktree in two copies of the same code"
status: done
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

One function that takes a branch (or none) and returns a worktree or the reason there is none. PR and
event workers use it. The base gate and the audit fix worker do not: they synced the checkout earlier
in the run and must not do it again.

## Acceptance

- For PR and event workers the steps are written once, and the flows only say which branch they
  need.
- The refusal of a dirty worktree covers an event without a branch too, or the issue's log says why
  not.

## Log

- **2026-12-24**: found by the planner of issue [109](109-agent-run-module.md).
- **2026-12-28**: opened, both gates are in `main`.
- **2026-12-28**: in progress, built by hand and not by the nightly pipeline.
- **2026-12-28**: done, `dispatch_common._prepare_worktree`. An event without a branch keeps getting a
  new tree on every attempt, uncommitted changes included. Only this job's own workers write there,
  and a refusal is a `skipped` row that uses no attempt and leaves the event unseen, so one timed-out
  worker that left edits would block its event until a person cleans up. The base gate and the audit
  fix worker are left alone: a second sync could put the fix on another commit than the one checked,
  or end the run as `checkout_busy` after its gate had failed or its findings had spent an attempt.
