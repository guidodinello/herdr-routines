---
id: "120"
title: "One rule for the state directory"
status: done
priority: low
area: runner
---

## Description

`$HERDR_PLUGIN_STATE_DIR`, else `~/.local/state/herdr-routines`, is written out in seven modules:
`claims`, `cli`, `config`, `findings`, `history`, `self_update` and `tick`.

## Design

One function answers where the state directory is, and each caller adds its own file name.

## Acceptance

- One function answers where the state directory is, and the others only add their file name.
- The paths do not change, with and without the variable: a test for each of the files.

## Log

- **2026-12-24**: found while doing issue [111](111-pipeline-run-state-module.md).
- **2026-12-24**: two of its three parts are done: #354 gave `reports` one owner in `history`, and
  #351 put the pipeline agent's name in `pipeline_state`. Only the state directory is left.
- **2026-12-28**: opened, the gate is in `main`.
- **2026-12-28**: in progress, built by hand and not by the nightly pipeline.
- **2026-12-28**: done. The rule lives in the leaf module `state_dir`. An empty variable means the
  default, and a leading `~` is not expanded, as in all seven copies before.
