---
id: "124"
title: "A retried pipeline run picks another issue than the run it replaces"
status: blocked
priority: low
area: pipeline
gate: "a pipeline job needs `retry_on`; no shipped job sets it on one"
---

## Description

A pipeline run claims an issue before it builds anything. A run that fails keeps its claim for 12
hours (`pick_feature.LEASE_HOURS`), because nothing may depend on a dead run to release it (issue
[040](040-dead-run-orphans-picked-issue.md)). The retry that `retry_on` gives a pipeline job, for
`no_report` or `quota_exhausted` for example, is a new run. It picks the next open issue, or ends
`no_feature` when there is none, and the issue that failed waits until a later run releases the
claim.

A failure that is retried by default comes before the claim, so only a job that sets `retry_on`
meets this.

## Design

Undecided. The options:

- **Go on with the failed run.** The retry starts the launcher with `--resume` and that run's id, as
  the watchdog does (`pipeline_watchdog._resume_argv`), so the stages that passed are kept. It needs
  the failed run's state file.
- **Give the issue back.** The claim of the failed run is released when its retry is scheduled, and
  the retry starts that issue again. The failed run's worktree and branch stay as they are.

## Acceptance

- A pipeline run claims an issue and ends without a report, and its job has
  `retry_on: [no_report]`: the retry works on the same issue, and no second issue is claimed.

## Log

- **2026-12-24**: found while planning issue [113](113-run-endings-module.md). Its first PR made
  `retry_on: [no_report]` work for a pipeline.
