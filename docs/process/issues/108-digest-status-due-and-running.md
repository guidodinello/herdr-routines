---
id: "108"
title: "The digest and `status` disagree with the tick about what is due or running"
status: in-progress
priority: medium
area: cli
---

## Description

The tick decides when a job is due and how long a run may take. The read-only commands answer the
same questions with their own rules, and get some of them wrong.

- The digest's missed-run check uses `timeout_ms` as the limit for every kind. A pipeline may run
  for `deadline_ms`, so a healthy one is listed as missed: with the shipped job files,
  `feature-pipeline` started at 02:00 is "missed" at 03:30 and at 08:00. The tick also allows
  gated, audit and multi-target runs longer than `timeout_ms`.
- `status` prints `due now` for a gated job whose `github_event` check is its trigger (issue
  [077](077-gated-github-event-checks-as-event-triggers.md)). The tick ignores that job's cron. `list` and the
  missed-run check read the same cron.
- The digest links a report only when it is named `<run_id>.md`. Pipeline reports are
  `pipeline-<id>.md` and multi-target reports `review-<run_id>.md`, so those rows have no link.

## Acceptance

- The digest uses the same run limit as the tick, for every kind.
- A job whose cron the tick ignores is never shown as due, scheduled or missed, in `status`,
  `list` or the digest.
- The digest links the report of every kind of run that wrote one.
- Tests go through the commands.

## Log

- **2026-12-24**: filed from the architecture review of `b774ebb`.
