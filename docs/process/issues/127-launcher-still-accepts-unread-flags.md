---
id: "127"
title: "The pipeline launcher still accepts five flags nobody passes"
status: blocked
priority: low
area: pipeline
gate: "Issue 123 is deployed on the Pi: its tick and watchdog no longer pass the flags"
---

## Description

Once issue [123](123-unread-prompt-file-and-launcher-flags.md) is in `main`, nothing passes
`--agent-name`, `--agent-kind`, `--model`, `--prompt-file` or `--wait-timeout-ms` to
`scripts/pipeline-launch.sh`. It keeps accepting them for one deploy: it runs from the pipeline's own
clone, which can be a day newer than the tick and the watchdog, and it refuses a flag it does not
know.

## Design

Drop the five flags from the launcher, from its usage text and from the comment above it.
`--deadline-epoch` becomes required: its default comes from `--wait-timeout-ms`.

`Job.prompt_file` goes too, once the job file on the Pi no longer sets it: a key the loader does not know
is an error.

## Acceptance

- The launcher refuses each of the five flags, and a launch without `--deadline-epoch`.
- The command the tick builds and the one the watchdog builds are both accepted.

## Log

- **2026-12-28**: split off from issue 123, as its last step.
- **2026-12-28**: added `Job.prompt_file`, which only keeps old job files loading.
