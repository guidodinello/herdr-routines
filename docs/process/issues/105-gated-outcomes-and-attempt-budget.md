---
id: "105"
title: "Gated jobs misreport outcomes, and a quota outage uses up a PR's fix attempts"
status: done
priority: high
area: runner
---

## Description

The gated flows (`gated_pr_flow`, `gated_event_flow`, `gated_base_flow`) run their own fix
workers and record how those runs ended differently from `runner`.

1. **A quota wall is not recognised.** `runner` records `quota_exhausted`, both when the marker
   appears while it waits and when opencode 2 only shows the screen after the prompt returns
   (issue [091](091-opencode2-failure-markers.md)). The gated flows record the first case as
   `agent_prompt_failed` and take the second for a normal finish.
2. **It then costs an attempt.** Each of those records counts against `max_attempts_per_target`,
   so three quota failures leave a PR skipped for good, even after the provider recovers.
3. **A spent budget is silent and repeated.** The PR flow writes a new `max_attempts_exceeded` row
   on every run and only notifies under `notify_policy: always`. The event flow already reports it
   once (issue [078](078-verify-gates-for-event-fix-workers.md)).
4. **Spent PRs block the others.** The PR flow applies `max_workers_per_tick` before it checks the
   attempts, so three spent PRs hold every slot and newer PRs never get a worker.
5. **The summary says `done` when the record says `failed`**, in the PR flow and in multi-target
   routines (`routine_targets_flow`).
6. **Five failure exits of `gated_base_flow` never notify** (issue
   [009](009-notification-policy-per-job.md): every terminal outcome notifies by default).
7. **Per-PR `skipped` rows have no `run_id` and no `trigger`.** A terminal row without a trigger
   counts as a cron run, so a manual run may be able to use up a cron occurrence. Not verified.

## Acceptance

- One function works out how a prompted agent ended (prompt error, blocked, quota on screen,
  settled). `runner` and the three gated flows all use it.
- A `quota_exhausted` attempt does not count against a PR or an event. After one, the job waits
  before it starts another worker, and only the first in a row notifies. An outage must not start
  an agent, or send a message, on every tick.
- A PR that runs out of attempts is reported once and does not take a worker slot.
- The printed summary and the history record always agree on the outcome.
- Every failure exit of `gated_base_flow` follows `notify_policy`.
- Tests drive the tick or the flow, and check history rows and notifications.

## Log

- **2026-12-24**: filed from the architecture review of `b774ebb`.
- **2026-12-24**: done. `runner.prompt_agent` classifies for all four callers. A quota wall costs no attempt (PR, event and base jobs) and the job starts no worker for 55 minutes, so a `*/30` cron does not wait 90. The per-tick cap counts workers started. Item 7 confirmed (a manual run that skipped a spent PR, or one with an unknown head, used up the cron occurrence) and fixed. Because a wall is a text match on the screen and costs nothing, two bounds hold a false one: the target goes to the back of the queue (PR and event flows, multi-target routines), and a streak of walls notifies again every 24 hours, naming the target and the marker.
- **2026-12-24**: after the review of PR 343. The wait is a deferral, like `checkout_busy`: the dispatcher skips a scheduled gated run with `quota_wait`, one row per wait and trigger, and the occurrence and a pending retry stay owed. The base gate therefore runs no checks during the wait. A run a person asked for (`run`, `/job`) ignores the wait and always notifies when it hits the wall. A marker on a finished worker's screen only explains a failure: in the PR and event flows a worker whose settle gates all pass is `done`. The base flow has no settle gates, so there the marker wins.
