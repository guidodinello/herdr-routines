---
id: "151"
title: "A review that failed is not told when its run is killed later"
status: blocked
priority: low
area: reliability
gate: "A person opens it: found while building or reviewing issues 128 and 135, not scheduled yet"
---

## Description

The row of a review target sends no message. A review that failed is told when its run ends. If a later worker
of the same run gets the tick killed, the run never ends, and the next one tells only about the review whose
worker was killed (issue [128](128-killed-tick-costs-a-pr-or-review-no-attempt.md)). With a budget of 1 nothing
ever names the one that failed.

## Design

The message of issue 128 also names a target out of attempts whose last attempt failed in a run that never
ended by itself. A review that was told by its own run is not told again.

## Acceptance

- Through the tick: review A fails, then review B's worker gets the tick killed. The next run names both, once.

## Log

- **2026-12-28**: found by the review of #377.
