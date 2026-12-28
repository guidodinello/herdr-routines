---
id: "125"
title: "An event run started by a poll leaves no trace until its worker ends"
status: done
priority: medium
area: runner
---

## Description

A run of a gated job with a `github_event` check that somebody asks for writes a `running` row
first, like the runs of the other kinds. One that a tick's poll starts does not: its first row about
an event is written when that event's worker has ended. While that worker runs:

- `status` shows the job's last ending instead of "running".
- If the tick is killed (a reboot, `TimeoutStartSec`), history has nothing about the run. Nobody is
  told, no attempt is counted, and the next poll starts a worker for the same event again, without
  end if the worker is what gets the tick killed.

## Design

Write a `running` row just before each worker starts, not at the poll: the job is polled on every
tick, and a quiet poll writes nothing (issue [115](115-event-gated-job-runs-and-polls.md)). The row
names the event (`event_id`, `event_number`, `target`) and has the run's own `run_id` and `trigger`.
It is written after the worktree is ready, so an event whose worktree is refused or cannot be made
does not add one on every poll.

One run can start several workers, one after the other (`max_workers_per_tick`), so there is one row
per worker. In a polled run the first one opens the run. A run that somebody asked for keeps its one
opening row, and the rows of its workers come after it.

After a kill the open run then holds back the job's polls until it is stale, as it does for the
other gated jobs, and its ending tells somebody. The killed run uses up an attempt of the event
whose worker was running, and of no other event. Without it the loop above only gets slower. So the
row counts as an attempt until the worker's own result, in the same run, takes its place. A run that
raises after its worker started uses one up too.

The `done` row of an event also carries the watermark so far (`last_seen_event_ids`). It used to be
only in the run's last row, which a killed run never writes: the finished event was new again.

The docstring of `schedule.open_run` states today's behaviour and changes with this.

## Acceptance

- While a worker started by a poll runs, `status` says "running".
- A tick is killed during that worker: a later tick ends the run as `stale_running_record` and
  somebody is told once.
- An event whose worker gets the tick killed every time stops being started.
- A run has two new events and the tick is killed during the second worker: the second event has used
  up an attempt, and the first keeps the result its worker had.
- An event whose worker finished is not started again after a kill.
- A quiet poll still writes no row.
- A poll whose worktree is refused or cannot be made writes no `running` row.

## Log

- **2026-12-24**: issue [112](112-due-and-run-limits-module.md) left this as it was. Filed while
  doing issue [113](113-run-endings-module.md).
- **2026-12-28**: opened. The design left open whether a killed run uses up an attempt of its event.
  It does: the third acceptance line needs it. Added that history names the event before each worker,
  since a run can start several.
- **2026-12-28**: in progress, built by hand and not by the nightly pipeline.
- **2026-12-28**: done. One `running` row per worker, which names its event, and no separate row to
  open a polled run. The `done` row of an event carries the watermark. A run that raises after its
  worker started also uses up an attempt. `run_limit_ms` did not change: a job with a `github_event`
  check always has `target: pr`, so its limit already counts every worker.
