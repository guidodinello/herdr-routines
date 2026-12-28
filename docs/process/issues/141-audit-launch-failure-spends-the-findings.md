---
id: "141"
title: "An audit's fix worker that never started spends its findings' attempt"
status: blocked
priority: low
area: reliability
gate: "A person opens it: found while building or reviewing issue 121, not scheduled yet"
---

## Description

An audit counts an attempt for each finding it hands to a fix worker. When the worker hits a quota wall the
attempts are given back (`give_back_attempts` in `audit_flow.py`). When its worktree cannot be made or its
agent does not start they are not, so a fault of the machine can use up a finding nobody worked on. Issue
[121](121-attempts-that-never-started-an-agent.md) settled this for PRs and events only.

## Design

Give the attempts back for a reason that `reasons.failed_to_launch` recognises too. An audit usually runs
once a day or less, so say in the plan whether it needs a limit of its own.

## Acceptance

- Through the tick: a fix worker whose agent does not start leaves the attempts of its findings as they were.
- An agent that started and failed still uses one up.

## Log

- **2026-12-28**: found by the planner of issue 121. Read from the code.
