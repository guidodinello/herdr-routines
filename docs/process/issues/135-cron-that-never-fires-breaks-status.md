---
id: "135"
title: "A cron that never fires passes `validate` and breaks `status` for every job"
status: done
priority: medium
area: config
---

## Description

`validate` accepts `cron: "0 0 30 2 *"`. Then `status` and `scheduled` end in a
`CroniterBadDateError` traceback and show no job at all. `next_fire` should say "never", as it does for
a fire more than a year away.

Close to it: croniter 8.0.0 leaves out the second pass of a wildcard cron tied to the one date on which
the clocks go back. `*/5 2 25 10 *` in `Europe/Madrid` gives 12 runs in 2026 and `*/5 2 * * *` gives 24.
No job is like that, so it only needs a line next to the rule.

## Design

`validate` reports a cron with no occurrence as an error that names the job and the cron, for `cron:` and
for `trigger.cron`. The loader does not refuse it, because one refused file stops the whole tick.

`schedule._occurrences_after` ends when no date is left, where croniter raises. So such a job is never
due, `next_fire` returns None for it, and the other jobs go on.

`schedule.ever_fires` searches the years of croniter's year field, 1970 to 2099, from a fixed start. The
answer for a cron does not change with the day it is asked.

A deploy onto a machine with such a job file is rolled back: self-update runs the new `validate`, which
fails, returns to the old commit, and sends the output in a notification.

## Acceptance

- `validate` exits 1 with one line that names the job and the cron, for `cron:`, `trigger.cron`, a
  disabled job and a gated event job.
- `status` and `scheduled` list every job: this one as "not due" and as "never (within 1y)".
- The tick runs the other jobs, and writes no row and sends no notification for this one.
- A cron on its last date still runs on that date.
- A cron whose year has passed is still accepted, and `status` and `scheduled` show it.
- `0 0 29 2 *` is still accepted.

## Log

- **2026-12-28**: found by the coder of issue 116. Reproduced with `validate`, `scheduled` and `status` on two scratch job files.
- **2026-12-28**: done. `validate` reports the cron instead of the loader refusing it: the tick runs no job
  when any job file has a load error, a recorded decision (`docs/pipeline/runs/20260831T012350Z/spec.md`),
  so a refusal would have stopped every job of the machine. The tick no longer notifies about such a job.
