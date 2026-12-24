---
id: "120"
title: "One rule for the state directory"
status: blocked
priority: low
area: runner
gate: "the refactorings of 2026-12-24 (109, 113, 114) are merged"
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
