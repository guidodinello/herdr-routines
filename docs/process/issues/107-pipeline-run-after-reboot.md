---
id: "107"
title: "After a reboot the tick closes a pipeline run that the watchdog then resumes"
status: done
priority: high
area: pipeline
---

## Description

When the host reboots during a pipeline run, the tick and the watchdog each decide alone, and the
result depends on which timer fires first.

- **Watchdog first:** it resumes the run once (issue
  [068](068-resume-a-pipeline-run-whose-orchestrator-died.md)). The tick sees a live run and waits, and the
  final outcome is recorded.
- **Tick first**, the usual order with the shipped timers: it records `failed (host_rebooted)` and
  sends a failure notification. The watchdog then resumes the same run anyway.
  `_open_pipeline_run` no longer sees it, so self-update is not held back, a manual `run` starts a
  second pipeline next to it, and the final outcome is never recorded.

Both orders are reproduced in a test, and each has its own passing test in the suite.

Two more faults in the same code:

- A resumed run loses part of its job. `_resume_run` writes a `running` record with no `trigger` or
  `attempt`, and relaunches without the job's `failure_markers`, so the defaults apply.
- `herdr-routines ps` never shows a pipeline's stage. It looks for `state.json` under the state
  directory, but `pipeline-prepare` writes it in the run's worktree. Reading the right file is not
  enough: `current_stage` is the last stage that passed its gate, not the one running now.

## Acceptance

- After a reboot the watchdog owns the run: it resumes it, or gives up and writes the report. The
  tick records what the report says and no longer closes a run because the host rebooted. The stale
  deadline check (`no_report`) stays, for when the watchdog never acts.
- A run that the tick has closed is never resumed.
- Both timer orders give the same history. While a resumed run is live, self-update waits and a
  manual `run` is refused. No failure notification goes out for a run that was resumed.
- A resumed run keeps its job's `failure_markers`, its trigger and its attempt.
- `ps` finds real runs and shows the stage that is running.
- One test covers both orders. It replaces
  `test_pipeline_fails_fast_on_host_reboot_before_deadline`, which pins the old behaviour.

## Log

- **2026-12-24**: filed from the architecture review of `b774ebb`.
- **2026-12-24**: done. After a reboot the watchdog alone decides; the tick records the report and
  holds `no_report` for an hour after boot (`WATCHDOG_AFTER_BOOT_GRACE_S`). A closed run is never
  resumed. The launch records `failure_markers` in the `running` record, and a resume carries them
  with the trigger and attempt. `ps` uses the watchdog's finder and reads the stage from the agent
  name; a run with no working agent still has no row. `prune reports` keeps a run's reports while
  its worktree holds a `state.json`.
