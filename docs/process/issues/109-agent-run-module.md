---
id: "109"
title: "One module that runs an agent in a pane"
status: done
priority: medium
area: runner
---

## Description

Open a pane, start the agent, wait until it is ready, send the prompt, wait for it to settle, work
out how it ended, save the screen, close the pane. That sequence is written six times: in
`runner`, `gated_pr_flow`, `gated_event_flow`, `gated_base_flow`, `dispatch_common` (the audit
agents) and `pipeline_run`.

The copies drift. #300 and #309 each had to edit five or six files for one change. Two start-race
fixes made in the runner on 2026-08-22 reached the pipeline on 2026-10-07 and 2026-11-28. Issue
[105](105-gated-outcomes-and-attempt-budget.md) exists because three copies never learned about
quota screens.

## Design

A deep module with a small interface. The caller says what to run (agent kind, model, directory,
prompt, limits, failure markers) and gets back a typed result that says how the run ended. The
pane, readiness, the wait loop, quota and blocked detection, the screen capture and the clean-up
are its implementation. What differs per kind (worktrees, prompts, verify gates, history records)
stays in the flows.

`fallback_model` moves into it. `config` accepts the key on gated and audit jobs, but nothing
reads it there, because the relaunch lives in `routine_flow`. Issue
[088](088-retries-ignored-outside-routines.md) set the rule: a key is never accepted and then
ignored. Multi-target runs keep their recorded rule of one attempt and no fallback.

## Acceptance

- `runner` and the three gated flows run their agents through the one module. The plan decides
  whether `pipeline_run` joins now, and the reason is written in the log below.
- `fallback_model` works for routine, gated and audit jobs when the quota runs out. `validate`
  reports it on a job where it has no effect.
- Apart from the fallback, history records, notifications and reports do not change.
- The behaviour is tested once, at the module's interface. Tests that only covered a deleted copy
  are deleted with it.

## Log

- **2026-12-24**: filed from the architecture review of `b774ebb`.
- **2026-12-24**: first PR. The sequence was written six times, and all six now go through
  `agent_run`. `pipeline_run` joins for start and readiness only (`start_agent`): a full join
  would also need a pane that stays open until the stage's gate has passed, a heartbeat hook, a
  provider error read from the session export, a fallback without markers and its own `stage_*`
  reasons. Five behaviour changes, listed in the PR. `fallback_model` follows in the second PR.
- **2026-12-24**: second PR, done. Gated and audit jobs now take `fallback_model`
  (`run_agent_with_fallback`, [failure-reaping](../../failure-reaping.md) §11), and `validate` warns
  where it can never act. Both agents share the job's one `timeout_ms`, so the run limit, the tick
  budget and what the systemd unit must allow stay as they were. `telegram_spawn` keeps its own
  start: it needs the branch and path of the worktree it creates for its reply, renames on a name
  collision instead of closing the holder, and deliberately does not wait for readiness, so
  `start_agent` would remove no code there.
