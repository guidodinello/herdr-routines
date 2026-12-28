---
id: "116"
title: "A daily job runs twice on the day the clocks go back"
status: done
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
stop for an hour. So do what Debian's cron does: a cron whose minute and hour fields do not start
with `*` runs at a set time, and runs once at each local time, at the first of the two instants. Any
other cron runs at every occurrence.

## Acceptance

- Through the tick, minute by minute over the repeated hour: `30 2 * * *` runs once and
  `*/5 * * * *` runs every five minutes.
- An hourly job that was down over the first pass runs at the second one.
- A retry of the first 02:30 is not dropped for the second one.
- The digest lists no missed run for the second 02:30, and after the first one `scheduled` names the
  next day.
- `docs/plan-v1.md` says what really happens.

## Log

- **2026-12-24**: found by the planner of issue [112](112-due-and-run-limits-module.md).
- **2026-12-28**: in progress. Decided to follow Debian's cron, so that nobody has to learn a rule of
  our own. No job of ours meets this today.
- **2026-12-28**: done. `schedule._occurrences_after` holds the rule, and both the owed and the next
  occurrence come from it. As in Debian's source, only the first character of a field counts: `*/5` is
  a wildcard, `0-59/5` is a set time. One deliberate change for a wildcard job that was down over the
  repeated hour: the second pass now counts, so the job is judged by its real latest occurrence, up to
  an hour later than before. The day the clocks go forward is unchanged.
