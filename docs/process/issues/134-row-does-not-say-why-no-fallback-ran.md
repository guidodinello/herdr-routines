---
id: "134"
title: "A gated or audit row does not say why its fallback was not started"
status: blocked
priority: low
area: observability
gate: "A person opens it: found while building or reviewing issues 116 to 125, not scheduled yet"
---

## Description

When a quota wall comes too late in a run, no agent is started on `fallback_model`. A routine's row says
so in its `error` (issue [118](118-routine-fallback-outside-time-budget.md)). For a gated or audit job
`run_agent_with_fallback` only logs it, and the row looks as if there were no fallback.

## Design

Add to the first agent's error what the log says, as is done when the second agent fails to start.

## Acceptance

- Through the tick, for a PR job and an audit: a wall with too little time left ends as
  `quota_exhausted`, and the `error` names the model that was not started and the time that was left.

## Log

- **2026-12-28**: found by the coder and the review of issue 118.
