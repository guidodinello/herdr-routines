---
id: "138"
title: "The weekly cleanup ignores `HERDR_PLUGIN_STATE_DIR`"
status: blocked
priority: low
area: reliability
gate: "A person opens it: found while building or reviewing issues 116 to 125, not scheduled yet"
---

## Description

`scripts/gc-all-repos.sh` has its own copy of the default clone folder and never reads
`HERDR_PLUGIN_STATE_DIR`. With the variable set for the runner, the cleanup finds no clones, does nothing
and exits 0. No unit in `deploy/systemd` sets the variable, so the units in the repo are not affected.

## Design

A command prints the folder from `state_dir.py` (issue
[120](120-one-rule-for-state-dir-and-agent-name.md)) and the script asks it. `REPOS_DIR` still wins.

## Acceptance

- With the variable set, the script visits the clones under it.
- With a folder that does not exist, it fails instead of exiting 0.

## Log

- **2026-12-28**: found by the coder and the review of issue 120.
