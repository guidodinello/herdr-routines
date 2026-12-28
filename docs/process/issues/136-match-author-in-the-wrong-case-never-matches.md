---
id: "136"
title: "A `match.author` in the wrong letter case never matches, and nothing says so"
status: blocked
priority: low
area: config
gate: "A person opens it: found while building or reviewing issues 116 to 125, not scheduled yet"
---

## Description

GitHub logins ignore case, but the poll compares `match.author` exactly. With `author: Alice` for the
login `alice` the job never fires and reports nothing.

Ignoring case is not a safe one-line fix. Such a job has an empty watermark, so every open issue of that
author would look new and get a worker.

## Design

Compare without regard to case, and make the read facts of issue
[122](122-event-watermark-does-not-record-how-it-was-read.md) tell the two comparisons apart, so that
the first `issues:opened` poll after the update takes a baseline.

## Acceptance

- An event by `alice` fires a job with `author: Alice`.
- Through the tick: after the update, such an `issues:opened` job adopts the open issues and starts no
  worker for them.
- A job whose case was right takes no new baseline.

## Log

- **2026-12-28**: found by the planner of issue 122. Read from the code.
