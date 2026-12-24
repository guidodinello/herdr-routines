---
id: "111"
title: "One module for a pipeline run's state"
status: done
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

- No other module reads or writes `state.json` or its keys.
- The module does not import the herdr client, and a test checks it.
- The keys on disk and the wording of the report stay compatible. The nightly pipeline runs from
  its own checkout, which is updated on every run, so it can be newer than the tick and the
  watchdog that read its files.
- Behaviour does not change.

## Log

- **2026-12-24**: filed from the architecture review of `b774ebb`.
- **2026-12-24**: done in `pipeline_state.py`. Seven places parsed the file by then (`ps` had
  stopped, with issue 107). Decided where the copies differed: a run is over when its report is at
  the recorded path, `pipeline-<run_id>.md` or `<run_id>.md` (`gc` checked only the second, so a run
  launched by hand with its own `--report` kept its branch and its PR); a report already at one of
  those paths when a run starts is removed; a state file that is not UTF-8 counts as no run, like
  one that is not JSON (before, `gc`, `pick-feature`, the tick and the watchdog stopped on it with
  an error); a linked worktree directory (issue 045) lists its run once; `gc` and `pick-feature` now
  log an unreadable file. A blank report file meaning "over" here and "not yet" to the tick is left
  to issue 113.
