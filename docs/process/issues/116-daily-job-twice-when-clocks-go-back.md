---
id: "116"
title: "A daily job runs twice on the day the clocks go back"
status: in-progress
priority: low
area: scheduler
---

## Description

On the day the clocks go back, `30 2 * * *` in `Europe/Madrid` has two 02:30s, an hour apart.
`schedule.occurrences_since` drops the second one only when both fall inside the same call. A tick
runs every five minutes, so the first run is already recorded when the second 02:30 arrives, and
`schedule.decide` answers `RUN` again. `docs/plan-v1.md` says this cannot happen.

Reproduced on 2026-12-24 with `decide` itself: last run at 00:32Z on 2026-10-25, now 01:31Z.

## Design

Skipping every occurrence in the repeated hour would be wrong for a `*/5` job, which would then
stop for an hour. So do what Debian's cron does: a cron without `*` in its minute and hour fields runs
at a set time, and runs once at each local time. Any other cron runs at every occurrence.

## Acceptance

- Through the tick, minute by minute over the repeated hour: `30 2 * * *` runs once and
  `*/5 * * * *` runs every five minutes.
- `docs/plan-v1.md` says what really happens.

## Log

- **2026-12-24**: found by the planner of issue [112](112-due-and-run-limits-module.md).
- **2026-12-28**: in progress. Decided to follow Debian's cron, so that nobody has to learn a rule of
  our own. No job of ours meets this today.
