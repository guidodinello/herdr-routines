---
id: "118"
title: "A routine's fallback gets a second full time limit that `validate` does not count"
status: blocked
priority: low
area: config
gate: "Look on the Pi at how much room `TimeoutStartSec` leaves. Counting the fallback raises what `validate` asks for, and `self-update` does not deploy when it asks for more than the unit allows"
---

## Description

When a single-target routine hits a model quota wall, `routine_flow._run_routine` starts it once
more on `fallback_model`, with the whole `timeout_ms` again. `schedule.tick_budget_ms`, which
`validate` compares with the `TimeoutStartSec` of the tick's systemd unit, counts one
`start_timeout_ms` and one `timeout_ms` for it. A wall late in a long run can then make systemd stop
the tick in the middle of the fallback. `schedule.run_limit_ms` also counts one `timeout_ms`, from
the `running` record the fallback gets, which is stamped with the dispatch start, so after a late
wall `status` can stop saying `running` while the fallback still works; the job lock keeps the tick
from closing the run.

The shipped unit allows 30,000 seconds, so this needs several long jobs in one tick.

## Design

Either `tick_budget_ms` counts two for a routine that has a `fallback_model`, or the fallback gets
what is left of the first `timeout_ms`, as issue [109](109-agent-run-module.md) (in progress) is to
do for gated and audit jobs. The second asks nothing of the unit, but a late wall then leaves the
fallback little time.

## Acceptance

- What `validate` asks for covers the longest a routine with a fallback can hold the tick.
- `validate` still accepts the shipped job files with the shipped unit.
- `status` says `running` for as long as the fallback works.

## Log

- **2026-12-24**: found by the planner of issue [109](109-agent-run-module.md).
