---
id: "122"
title: "An event watermark does not record what it was read with"
status: in-progress
priority: low
area: reliability
---

## Description

Event poll rows name the `query` they polled, and nothing else about the read. The watermark holds
only the events of one repository that passed `match` and, when `match.author` is missing, the
trusted-author rule. Change any of those under the same job name and the next poll compares its
events with a watermark read another way:

- A job pointed at another repository compares with the old repository's events. With
  `issues:opened` it takes no baseline and runs for every open issue there, except the ones whose
  number the old watermark holds.
- A changed `match.label` or `match.author`, or a newly trusted author, takes no baseline either:
  every older open issue that now passes gets a worker.

## Design

The rows that carry `last_seen_event_ids` also carry what they were read with: the polled
`owner/repo`, `match`, and the trusted authors when `match.author` is missing.
`_last_seen_event_ids` compares them next to `query`, and a change in any of them takes a baseline,
as a changed `query` does. A row without them counts, as today. Both polls: the gated one and the
tick's own.

The cost: events that were new and still waiting for a worker, over the cap or to be retried, are
adopted with the rest and never run.

## Acceptance

- Through both polls, each of these takes a baseline: a job re-pointed under the same name, a changed
  `match`, and a newly trusted author on a job with no `match.author`.

## Log

- **2026-12-24**: found by the second review of the change for issue
  [110](110-github-facts-module.md) (the repository) and by the third (`match` and the trusted
  authors).
- **2026-12-28**: opened, the gate is in `main`.
- **2026-12-28**: in progress, built by hand and not by the nightly pipeline.
