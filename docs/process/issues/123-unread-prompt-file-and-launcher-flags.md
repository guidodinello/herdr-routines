---
id: "123"
title: "`prompt_file` is required and five launcher flags are passed for nothing"
status: done
priority: low
area: pipeline
---

## Description

`prompt_file` is required for a `kind: pipeline` job and `validate` checks that it exists, but
nothing reads the file: the launcher no longer starts an orchestrator agent. The tick still passes
`scripts/pipeline-launch.sh` five flags from that time: `--agent-name`, `--agent-kind`, `--model`,
`--prompt-file` and `--wait-timeout-ms`. The watchdog passes `--agent-name` and `--wait-timeout-ms`
when it resumes a run.

The launcher does nothing with `--agent-kind`, `--model` and `--prompt-file`. It still requires
`--agent-name`, and writes it to its log. It uses `--wait-timeout-ms` only when `--deadline-epoch`
is missing, which both always pass.

## Design

The launcher runs from the pipeline's own clone and can be a day newer than the tick and the
watchdog, never older: the tick updates the clone before every launch, and `self-update` waits while
a run is open. `herdr-routines run <job> --run-id ID` did not update it, so it could start a launcher
that still requires `--agent-name`, and report success. The launcher refuses a flag it does not know,
so it must keep accepting all five here:

1. The launcher stops requiring `--agent-name`. It still accepts all five flags.
2. The tick and the watchdog stop passing them, and `prompt_file` stops being required. It stays a
   known key that no kind reads, so that a job file that keeps it still loads.
3. `run --run-id` updates the clone before it launches. If it cannot, it launches nothing.

Dropping the flags from the launcher is issue
[127](127-launcher-still-accepts-unread-flags.md), a deploy later. Do not do it here.

## Acceptance

- A pipeline job without `prompt_file` loads and launches.
- The launcher still starts a run for a tick, and resumes one for a watchdog, that pass the five
  flags.
- `validate` warns that nothing reads the key of a job file that keeps `prompt_file`, and exits 0,
  whether or not the file exists.
- `run --run-id` starts the launcher that is on the remote. When the clone cannot be updated, or
  another run holds it, it prints why and exits 1.

## Log

- **2026-12-24**: filed from the review of the second PR of issue 114.
- **2026-12-28**: opened with the first two of its three steps, which can ship together. The third
  has to wait for a deploy, and an issue is built in one PR, so it is issue 127.
- **2026-12-28**: in progress, built by hand and not by the nightly pipeline.
- **2026-12-28**: done. `prompt_file` stays a key that no kind reads, because an unknown key would
  stop the live job file from loading. `run --run-id` now updates the clone first. A watchdog resume
  does not, and is safe because `self-update` waits while a run is open.
  `docs/pipeline/orchestrator-prompt.md` stays: the runner's `validate` from before this issue looks
  for it in the clone. Take `prompt_file` out of a live job file only after the runner has this change.
