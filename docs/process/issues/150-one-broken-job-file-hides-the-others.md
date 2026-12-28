---
id: "150"
title: "One broken job file hides every job from `status` and stops the digest"
status: blocked
priority: medium
area: observability
gate: "A person opens it: found while building or reviewing issues 128 and 135, not scheduled yet"
---

## Description

The tick runs no job while any job file has an error. That is a recorded decision
([spec](../../pipeline/runs/20260831T012350Z/spec.md)). But the commands that would show the problem stop too,
since all of them load the jobs through `cli._load_config_or_exit`:

- **`status` and `scheduled`** exit 1 and list nothing. The spec wants them to list the jobs that loaded.
- **`digest`** exits before it sends anything, and no unit in `deploy/` has an `OnFailure`. So after a mistake
  in one file every job stops, and only the log and the failed units say so.

## Design

`status` and `scheduled` list the jobs that loaded, print the errors, and exit 1. `digest` sends its message
with the errors at the top. The tick does not change.

## Acceptance

- With one good and one broken file: `status`, `scheduled` and `scheduled --json` list the good job and exit 1.
- `digest` sends a message that names the broken file.
- `tick` still starts nothing and exits 1.

## Log

- **2026-12-28**: found by the planner of issue 135. `status` and `scheduled` reproduced with one good job and one cron that
  does not parse. The digest was read from the code.
