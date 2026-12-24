---
id: "113"
title: "One module for how a run ends"
status: done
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
- A PR list GitHub does not answer fails the run instead of reading as no PRs.
- A gated job's quota wall, and its repository or GitHub out of reach, are told once while they
  last, then daily, and so is an event poll's outage. A run a person asked for always tells.
- Edits a fix worker leaves are named whatever it ended as, and told again when a later worker
  dirties a tree somebody cleaned.
- A pipeline run sends one message, from the tick.
- A run that raises is told. For a gated job, and for an error before any run, once while it
  keeps happening, then daily.
- Every row is written before its message, and an audit failure sounds like any other failure.
- A run's final row names its trigger, and its report when it has one.

## Log

- **2026-12-24**: filed from the architecture review of `b774ebb`.
- **2026-12-24**: done in two steps. The first makes reasons data: `reasons.py` holds each
  reason's rule, the pipeline's own reason reaches history, `retry_on: [no_report]` relaunches a
  pipeline, and the retry of an event run keeps its event. A blank report is not a report, for
  `pipeline_state` as for the tick; a report that cannot be read counts as one for
  `pipeline_state`, so that the watchdog does not resume a finished run. Still open: one module
  that writes the record and decides the notification, the second step. Both attempt budgets stay
  as they were; [121](121-attempts-that-never-started-an-agent.md) holds that question.
- **2026-12-24**: the second step is done. `endings.py` writes every row that ends a run and sends
  its message; the flows say how the run ended. They still write their own `running` rows. The
  retry is scheduled by the tick from the row, and attempts are counted by reading rows against the
  rules in `reasons.py`. Not covered: a run whose job was renamed or removed from the config while
  it was in flight is told by nobody.
