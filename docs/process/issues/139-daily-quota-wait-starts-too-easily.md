---
id: "139"
title: "The daily wait after quota walls can start too early or last a night too long"
status: blocked
priority: low
area: reliability
gate: "A person opens it: found while building or reviewing issues 116 to 125, not scheduled yet"
---

## Description

Since issue [117](117-repeated-quota-walls-on-one-target.md) a target with 8 or more quota walls in a
row, over more than five hours, is tried once a day. Three loose ends in `auto_fix.quota_queue`:

1. **Separate outages add up.** Only a worker that ends without a wall starts the count again. A PR that
   hits 4 walls in one outage, then needs no worker for weeks, and hits 4 more in another has 8 in a row
   that span weeks. It then waits a day, although no outage was longer than one usage window.
2. **A nightly job can skip a night.** The wait is 23 h 55 min, start to start. A run that starts more
   than 5 minutes earlier than the night before still finds the target waiting.
3. **The text leaves out a case.** The docstring and `docs/failure-reaping.md` say that only a worker
   that ends without a wall starts the count again. A `failed` row from before a worker started does too,
   as intended.

## Design

- Two walls further apart than the longest wait between two tries of a target (`QUOTA_WALL_MEMORY` plus
  some room) are not in a row. A daily wall must still follow the one of the day before.
- For the second one, more room in `QUOTA_DAILY_WAIT`. It must not be shorter than
  `endings._REMIND_AFTER`, or some walls go untold, so the two change together.

## Acceptance

- Through the tick: 4 walls, three weeks without a worker, then 4 walls. The target is still tried every
  hour.
- A target that always matches still gets one worker a day after its first 8.
- A nightly job that starts 10 minutes earlier than the night before tries a waiting target.

## Log

- **2026-12-28**: found by the review of issue 117. The first one was reproduced with a small script.
