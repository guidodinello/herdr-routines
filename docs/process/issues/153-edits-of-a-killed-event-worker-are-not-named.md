---
id: "153"
title: "The edits that a killed event worker left are not named"
status: blocked
priority: low
area: reliability
gate: "A person opens it: found while building or reviewing issues 128 and 135, not scheduled yet"
---

## Description

When the last worker of a PR is killed with the tick, the message that says the PR is out of attempts names the
worktree with its uncommitted changes (issue [128](128-killed-tick-costs-a-pr-or-review-no-attempt.md)). For an
event the message names the event only: its `running` row names no worktree, and the event flow keeps track of
what was told in its own way. The edits are kept, but nobody knows where.

Close to it: the run report of a PR job has a section "Uncommitted changes kept for a human". It lists the trees
found while workers were started, so the tree of a PR given up this way is only in the message and in history.

## Design

The event's `running` row names the worktree, and the message about its attempts names the tree as it does for a
PR. The report lists every tree the run told about.

## Acceptance

- Through the tick, budget 1: an event worker leaves edits and kills the tick. One message names the tree.
- The report of a PR run lists the tree that its message about a spent PR names.

## Log

- **2026-12-28**: found by the coder of issue 128. The event case was reproduced, the report was read from the code.
