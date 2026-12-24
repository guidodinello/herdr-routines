---
id: "115"
title: "Event-gated jobs: manual runs take the wrong path, quiet polls notify"
status: done
priority: medium
area: scheduler
---

## Description

A gated job whose check is a `github_event` query is polled on every tick since issue
[077](077-gated-github-event-checks-as-event-triggers.md). Two things still worked as if its cron ran it:

1. **`herdr-routines run` and `/job` ran the PR health gate.** The job's events were never read, and
   an unhealthy `auto/*` PR got a fix worker even when the query did not match it.
2. **A poll with nothing new was not quiet.** Every tick wrote a `done` row and, with the default
   `notify_policy`, sent a "done" notification: one every five minutes. `deploy/jobs.example.yaml`
   promises that a clean poll costs only the read.

## Acceptance

- `run` and `/job` poll the job's events and start a worker for a new one, up to
  `max_workers_per_tick`.
- A poll by the tick that starts no worker writes no row and sends nothing, except when the watermark
  changed or the previous poll failed. An event that cannot get a worker (attempts spent, uncommitted
  changes in its worktree) is reported once.
- A run that somebody asked for always closes its `running` row and says how it ended, also during an
  outage or for an event that the tick already reported.

## Log

- **2026-12-24**: found while reading the event flow for issue
  [105](105-gated-outcomes-and-attempt-budget.md); both reproduced by a test before the fix. The rule
  for a quiet poll is the one `trigger.event` already had. A run that somebody asked for ignores the
  wait after a model quota wall, as in 105.
