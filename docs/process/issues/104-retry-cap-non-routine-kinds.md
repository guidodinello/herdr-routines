---
id: "104"
title: "`retry_attempts` only caps retries for routines"
status: done
priority: high
area: scheduler
---

## Description

`retry_attempts` says how many times a run that failed before its agent started may be tried
again on a later tick (issue [088](088-retries-ignored-outside-routines.md)). Only
`kind: routine` respects it. A gated, audit or pipeline job runs again on every tick for as long
as the failure lasts.

`tick._maybe_schedule_retry` reads the number of retries so far from `attempt` on the job's last
terminal record. Only `routine_flow` writes the retry number there. Audit and pipeline records
have no `attempt`, and in the gated flows `attempt` means something else (earlier fix attempts on
one PR), so every failure looks like the first one.

Measured with a repo sync that always fails, over three simulated hours:

| Job | Kind | Runs allowed | Runs made |
|---|---|---|---|
| `nightly-dep-audit` | routine | 2 | 2 |
| `babysit-prs` | gated | 12 | 36 |
| `audit-type-health` | audit | 2 | 36 |
| `feature-pipeline` | pipeline | 2 | 36 |

The pipeline's reconcile has a second fault: it always passes the cron trigger to
`_maybe_schedule_retry`, so a pipeline run started by hand that fails this way schedules an
automatic retry too (found by reading the code, not reproduced).

`test_every_kind_retries_pre_agent_failure_on_a_later_tick` misses the first fault because its
second attempt succeeds.

## Acceptance

- For every kind, an occurrence that keeps failing with a retryable reason runs at most
  `1 + retry_attempts` times. The next cron occurrence starts counting again.
- The retry number comes from the occurrence being retried. A pipeline is reconciled on a later
  tick, so for it that means the `running` record.
- A run started by hand never schedules an automatic retry, whatever its kind.
- Tests drive the tick for each kind with a failure that never clears, and count the runs.

## Log

- **2026-12-24**: filed from the architecture review of `b774ebb`.
- **2026-12-24**: fixed. The retry number comes from the dispatched occurrence; a pipeline reads it,
  and its trigger, from the launch's `running` record (the first one for the run, since a watchdog
  resume writes neither). Beyond the description: a pending retry is dropped only while a newer cron
  occurrence is still owed (one after the job's last scheduled terminal record), even one that came
  after the retry was due (host off, checkout busy), so it never takes that occurrence's place. A
  fire that a live agent's skip already consumed does not drop it, and the retry of an event run is
  never dropped by a cron fire.
