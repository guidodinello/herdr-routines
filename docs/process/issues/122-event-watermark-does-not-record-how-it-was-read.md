---
id: "122"
title: "An event watermark does not name the repository it was read from"
status: blocked
priority: low
area: reliability
gate: "issue 113 is done: its second PR rewrites these rows"
---

## Description

Event poll rows do not name the repository they polled. A job pointed at another repository under the
same name compares its events with the old repository's. With `issues:opened` it takes no baseline and
runs for every open issue there, except the ones whose number the old watermark holds.

## Design

The rows that carry `last_seen_event_ids` also carry the polled `owner/repo`, and
`_last_seen_event_ids` compares it next to `query`. A row without one counts, as today. Both polls:
the gated one and the tick's own.

## Acceptance

- A job re-pointed under the same name takes a baseline, through both polls.

## Log

- **2026-12-24**: found by the second review of the change for issue
  [110](110-github-facts-module.md).
