---
id: "143"
title: "A PR whose head commit is unknown is skipped on every run and nobody is told"
status: blocked
priority: low
area: observability
gate: "A person opens it: found while building or reviewing issue 121, not scheduled yet"
---

## Description

When GitHub does not give the head commit of a PR, no worker starts and the run writes a `skipped` row with
`pr_head_unknown`. While that lasts, every run writes the same row again, and no message is ever sent.

## Design

Tell it once while it lasts, as `endings.py` does for other lasting failures. One blip is not
news: tell it from the second run in a row.

## Acceptance

- Through the tick: a PR without a head for a day is told once.
- A PR without a head in one run only is not told.

## Log

- **2026-12-28**: found by the planner of issue 121. Read from the code. Nobody has seen it last.
