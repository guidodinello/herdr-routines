---
id: "111"
title: "One module for a pipeline run's state"
status: in-progress
priority: medium
area: pipeline
---

## Description

A pipeline run's state is a `state.json` in its worktree, plus a report that marks the end. Eight
places in six modules parse that file, each with its own key checks: `pipeline_run`,
`pipeline_watchdog` (twice), `pipeline_flow`, `ps`, `gc` and `pick_feature` (twice). The rule for
where the file lives, and for when a run is over, is copied as well. `ps` looked in the wrong
directory (issue [107](107-pipeline-run-after-reboot.md)) because of that.

`gc.py` and `pick_feature.py` copy the rules on purpose, so that they do not import the herdr
client. A module that only knows about files does not import it either.

## Design

A module that owns the path, the keys, reading, atomic writing, "is this run over" and "which stage
is running". Its callers never see a key name.

## Acceptance

- No other module names `state.json` or its keys.
- The module does not import the herdr client, and a test checks it.
- The keys on disk and the wording of the report stay compatible. The nightly pipeline runs from
  its own checkout, which is updated on every run, so it can be newer than the tick and the
  watchdog that read its files.
- Behaviour does not change.

## Log

- **2026-12-24**: filed from the architecture review of `b774ebb`.
