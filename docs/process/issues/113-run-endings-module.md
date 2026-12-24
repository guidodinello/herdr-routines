---
id: "113"
title: "One module for how a run ends"
status: in-progress
priority: medium
area: runner
---

## Description

A run ends with a history record, a notification and sometimes a retry. 67 places in 11 modules
build a `HistoryRecord` by hand, and each decides again which fields it carries, whether it counts
as a cron run, whether to notify, and what the summary line says. Reasons are free text that
`retry`, `auto_fix`, `digest` and `tick` compare against their own lists. Issues
[104](104-retry-cap-non-routine-kinds.md) and [105](105-gated-outcomes-and-attempt-budget.md) are
what happens when two places decide differently.

The pipeline has more than 20 failure reasons, but its report only passes on three. The rest reach
the history and the notification as `orchestrator_failed`.

## Design

A module that is told how a run ended and does the rest: the record, the notification policy, the
retry decision, whether an attempt was used up, and the summary line.

## Acceptance

- The flows say how a run ended. They do not build records or decide about notifications.
- Reasons are typed. Each one says whether it can be retried and whether it uses up an attempt,
  and no other module keeps its own list.
- The pipeline's real failure reason reaches the history and the notification.
- A blank report file means the run is over to `pipeline_state` and "no report yet" to the tick.
  Settle it, or say in the log why not.
- Rows written before this change still read correctly (issue
  [064](064-enforce-history-extra-on-write.md): typed on write, open on read).

## Log

- **2026-12-24**: filed from the architecture review of `b774ebb`.
