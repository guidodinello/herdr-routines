---
id: "144"
title: "A run a person asks for says nothing about a PR that is out of attempts"
status: blocked
priority: low
area: observability
gate: "A person opens it: found while building or reviewing issue 121, not scheduled yet"
---

## Description

A person runs a PR job to get a PR fixed that is over `max_attempts_per_target`. If an earlier run already
reported that, this one only counts the PR as skipped and does not say which or why. An event job repeats
the row and the message in the same case.

## Design

In `gated_pr_flow.py`, report a spent PR again in a run a person asked for, as `gated_event_flow.py` does.

## Acceptance

- Through the tick: a person's run names each PR that is out of attempts, also when that was reported before.
- A run of the timer stays quiet about it.

## Log

- **2026-12-28**: found by the planner of issue 121. Read from the code.
