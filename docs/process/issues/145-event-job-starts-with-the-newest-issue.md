---
id: "145"
title: "An event job on opened issues starts with the newest, so an old one can wait for good"
status: blocked
priority: low
area: reliability
gate: "A person opens it: found while building or reviewing issue 121, not scheduled yet"
---

## Description

A job with `query: issues:opened` gets the open issues newest first (`open_issues` in `github.py`), and
the event flow keeps that order. A poll starts at most `max_workers_per_tick` workers (3 by default, 1
in the example event job). While new issues keep arriving faster than workers are started, an older one is never
reached.

## Design

Order the new events oldest first before `auto_fix.quota_queue`, as PR jobs and reviews do. Look at what
the order means for PR queries too.

## Acceptance

- Through the tick: with one worker per poll and three new issues, the workers start in the order in
  which the issues were opened.
- An issue whose worker failed, or that hit a quota wall, still goes back as today.

## Log

- **2026-12-28**: found by the review of issue 121. Read from the code.
