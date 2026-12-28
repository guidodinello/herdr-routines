---
id: "130"
title: "A re-pointed event job inherits the attempts of the old repository"
status: blocked
priority: low
area: reliability
gate: "A person opens it: found while building or reviewing issues 116 to 125, not scheduled yet"
---

## Description

Attempts, quota walls and "already reported" are counted by event id, such as `evt-ci-7`, which does not
name the repository. After an event job is pointed at another repository under the same name, PR 7 there
starts with the attempts of the old PR 7. With `max_attempts_per_target: 1` it never runs, and the poll
says nothing if the old one was already reported. Issue
[122](122-event-watermark-does-not-record-how-it-was-read.md) fixed the watermark, not these counts.

## Design

The rows of an event also say which repository it is from, and the counts read only the rows of the
repository polled now: those three, and the failed launches of issue
[121](121-attempts-that-never-started-an-agent.md). A row that does not say counts, as today.

## Acceptance

- Through the tick: a job whose PR 7 used up its attempts is pointed at another repository, and PR 7
  there gets a worker.
- History from before the change counts as it does today.

## Log

- **2026-12-28**: found by the planner and the review of issue 122. Read from the code.
- **2026-12-28**: issue 121 added a count of failed launches, which is kept the same way.
