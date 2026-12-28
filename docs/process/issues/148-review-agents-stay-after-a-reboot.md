---
id: "148"
title: "Review agents are not closed after a reboot"
status: blocked
priority: low
area: reliability
gate: "A person opens it: found while building or reviewing issues 128 and 135, not scheduled yet"
---

## Description

After a reboot herdr restores every pane's agent, and the tick closes those of the run that died
(`_reap_agents_of_rebooted_run`), because each one takes about 550 MB. It knows them by `_is_job_agent`, which
does not know the names of review agents (`rt-<job>-rv<hash>-...`, from `build_review_agent_name`). They stay.

## Design

`_is_job_agent` recognises the names that `build_review_agent_name` makes, the cut job name included. It must
still not claim an agent of a job whose name starts the same.

## Acceptance

- Through the tick: a review run that died in a reboot has its agent closed, and the row names it.
- An agent of another job whose name starts with the same 13 characters stays.

## Log

- **2026-12-28**: found by the planner of issue 128. Read from the code.
