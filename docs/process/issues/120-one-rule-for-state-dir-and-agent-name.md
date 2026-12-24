---
id: "120"
title: "One rule for the state directory, and one for a pipeline agent's name"
status: blocked
priority: low
area: runner
gate: "the refactorings of 2026-12-24 (109, 113, 114) are merged"
---

## Description

`$HERDR_PLUGIN_STATE_DIR`, else `~/.local/state/herdr-routines`, is written out in eight places:
`claims`, `cli`, `config`, `findings`, `history`, `runner`, `self_update` and `tick`.
`pipeline_state._default_reports_dir` derives it from the history path instead, so `reports` is
named by two rules.

`pipeline_state` owns the format of a pipeline agent's name (`agent_name`,
`stage_from_agent_name`), but `HerdrClient.pipeline_agent_panes_by_status` matches `pl-` and the
run id as a substring.

## Design

One function answers where the state directory is, and each caller adds its own file name. The
agent name is recognised by the module that builds it.

## Acceptance

- One function answers where the state directory is, and the others only add their file name.
- `reports` has one owner.
- A pipeline agent's name is recognised in one place.
- The paths do not change, with and without the variable: a test for each of the files.

## Log

- **2026-12-24**: found while doing issue [111](111-pipeline-run-state-module.md).
