---
id: "118"
title: "A routine's fallback gets a second full time limit that `validate` does not count"
status: done
priority: low
area: config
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

The fallback gets what is left of the first `timeout_ms`, as issue [109](109-agent-run-module.md) did
for gated and audit jobs. So `timeout_ms` means the same for every kind, and the systemd unit needs
nothing new. The cost: a wall late in a run leaves the fallback little time.

The time is counted from the dispatch, and the fallback's own start comes out of it, for gated and
audit jobs too. One function, `agent_run.too_late_for_fallback`, says for every kind when too little
is left to start a second agent: less than 5 minutes, or half the limit when that is less. The run
then ends as the quota failure it is, with no rows for a fallback that never ran.

The other way, `tick_budget_ms` counting two for a routine that has a `fallback_model`, raises what
`validate` asks for, and `self-update` does not deploy when that is more than the unit allows.

## Acceptance

- What `validate` asks for covers the longest a routine with a fallback can hold the tick.
- `validate` still accepts the shipped job files with the shipped unit.
- `status` says `running` for as long as the fallback works.
- With too little time left, the run ends as `quota_exhausted`, its row says why no fallback was
  started, and a `retry_on` that names it still gets its retry.

## Log

- **2026-12-24**: found by the planner of issue [109](109-agent-run-module.md).
- **2026-12-28**: in progress, with the fallback sharing the first time limit. That needs no look at
  the unit on the Pi, which was the gate.
- **2026-12-28**: done. The fallback runs until a deadline set at the dispatch, its start included,
  and gated and audit fallbacks use the same rule. A wall with too little time left starts no
  fallback. A routine's row says so in its `error`; for a gated or audit job only the log does.
