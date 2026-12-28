---
id: "137"
title: "`run <pipeline> --run-id X` says it resumes, but starts again"
status: blocked
priority: low
area: pipeline
gate: "A person opens it: found while building or reviewing issues 116 to 125, not scheduled yet"
---

## Description

The help of `--run-id` says "resume with an existing run id". For a pipeline, `_cmd_run_pipeline` starts
the launcher without `--resume`, so the run picks and claims an issue again, and tries to create a branch
that exists. The watchdog does pass `--resume` and `--state-json`.

Two leftovers of the orchestrator agent in the same code:

- The live-agent check of a pipeline looks for `rt-<job>`. Its agents are named `pl-<stage>-<run_id>`, so
  it never finds one. The check of the unit next to it does the work.
- Comments in `scripts/pipeline-launch.sh` and `tick.py` still describe that agent.

## Design

With the `state.json` of that run on disk, pass `--resume` and `--state-json`, from the function that
builds the watchdog's command. Without it, refuse and say so. Remove the check that never matches and
correct the comments.

## Acceptance

- `run <pipeline> --run-id X --dry-run` prints a command that resumes X.
- With no `state.json` for X it launches nothing and exits 1.

## Log

- **2026-12-28**: found by the planner and the coder of issue 123. Read from the code, not run.
