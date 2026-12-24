---
id: "123"
title: "`prompt_file` is required and five launcher flags are passed for nothing"
status: blocked
priority: low
area: pipeline
gate: "the PRs of the 2026-12-24 architecture review are in main"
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
watchdog, and it refuses a flag it does not know. So each step ships a deploy apart:

1. The launcher stops requiring `--agent-name`. It still accepts all five flags.
2. The tick and the watchdog stop passing them, and `prompt_file` stops being required.
3. The launcher drops them.

## Acceptance

- A pipeline job without `prompt_file` loads and launches.
- At each step, the launcher of that day starts a run for the tick, and resumes one for the
  watchdog, of the day before.
- `validate` says nothing new about a job file that keeps `prompt_file`, or says the key can go.

## Log

- **2026-12-24**: filed from the review of the second PR of issue 114.
