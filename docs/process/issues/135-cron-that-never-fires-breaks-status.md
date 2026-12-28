---
id: "135"
title: "A cron that never fires passes `validate` and breaks `status` for every job"
status: blocked
priority: medium
area: config
gate: "A person opens it: found while building or reviewing issues 116 to 125, not scheduled yet"
---

## Description

`validate` accepts `cron: "0 0 30 2 *"`. Then `status` and `scheduled` end in a
`CroniterBadDateError` traceback and show no job at all. `next_fire` should say "never", as it does for
a fire more than a year away.

Close to it: croniter 8.0.0 leaves out the second pass of a wildcard cron tied to the one date on which
the clocks go back. `*/5 2 25 10 *` in `Europe/Madrid` gives 12 runs in 2026 and `*/5 2 * * *` gives 24.
No job is like that, so it only needs a line next to the rule.

## Design

The loader refuses a cron with no occurrence, and names the job and the cron. `next_fire` returns None if
one still gets there.

## Acceptance

- `validate` reports the job, and the other jobs of the folder still load.
- `status` and `scheduled` list the other jobs.
- `0 0 29 2 *` is still accepted.

## Log

- **2026-12-28**: found by the coder of issue 116. Reproduced with `validate`, `scheduled` and `status` on two scratch job files.
