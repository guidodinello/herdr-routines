---
id: "133"
title: "The run limit leaves out some waits of an agent run"
status: blocked
priority: low
area: config
gate: "A person opens it: found while building or reviewing issues 116 to 125, not scheduled yet"
---

## Description

`run_limit_ms` says when a `running` row is stale, and `tick_budget_ms` what the systemd unit must allow.
Both take an agent run as `timeout_ms`, the second plus one `start_timeout_ms`. A run can also wait for:

| Wait | Default |
|---|---|
| `herdr.agent_start` | `start_timeout_ms` + 10 s |
| `_wait_for_agent_ready` | `start_timeout_ms` again |
| the grace of the prompt | 30 s |
| the nudge for a missing report | 120 s |

With a start limit of 120 s that is up to 400 s past `timeout_ms`, and `STALE_MARGIN` allows 300 s. So a
slow run can be called stale while it still works.

## Design

`agent_run` says how long one agent can take, start to end, and both functions use that. `validate` then
asks the unit for more, and `self-update` does not deploy when the unit allows less: look at the unit on
the Pi first.

## Acceptance

- The longest run that `agent_run` allows is not stale, for each kind of job.
- `validate` accepts the shipped job files with the shipped unit.

## Log

- **2026-12-28**: found by the planner of issue 118. Read from the code.
