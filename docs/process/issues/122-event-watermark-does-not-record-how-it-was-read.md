---
id: "122"
title: "An event watermark does not record what it was read with"
status: done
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
`owner/repo` (`repo`), `match`, and the trusted authors when `match.author` is missing
(`trusted_authors`, with the `gh` user). One function writes them and one compares them, for both
polls: the gated one and the tick's own.

| What changed | `issues:opened` | `prs:labels`, `ci:failed` |
|---|---|---|
| `query` or the repository | baseline | starts afresh: what matches there now runs, as on a first poll |
| `match`, or the trusted authors when `match.author` is missing | baseline | keeps its watermark: what was handled stays handled, and only PRs that match now for the first time run |
| nothing, or the row does not say | keeps its watermark | keeps its watermark |

A PR query has no baseline, so a watermark that does not count makes every matching PR new. That is
why trusting one more author must not discard it.

- **The latest row with a watermark decides alone.** When it was read another way, no older row is
  looked up: that one misses what happened since. So a job pointed at A, then at B, then at A again
  takes a baseline too.
- **`match` is compared exactly, also the letter case of `match.author`**, because the poll compares
  it that way: correcting `alice` to `Alice` turns a poll that matched nothing into one that matches
  every issue by Alice. The repository and the trusted authors are compared without regard to case,
  order or duplicates.
- **A quiet poll writes one row when the latest one does not say how it was read, or says something
  else.** This is the one exception to the rule of issue
  [115](115-event-gated-job-runs-and-polls.md). Without it, a quiet job would keep a row from
  before this change, which counts for any read.

The cost: on a new baseline, issues that were new and still waiting for a worker, over the cap or to
be retried, are adopted with the rest and never run. An `issues:opened` poll without `match.author`
asks `gh` who is logged in twice.

Not changed: on `prs:labels` the event id holds the label, so a changed `match.label` runs a handled
PR again.

## Acceptance

Through both polls:

- With `issues:opened`, each of these takes a baseline: a job re-pointed under the same name, a
  changed `match`, a newly trusted author or another `gh` user on a job with no `match.author`.
- With `prs:labels` and `ci:failed`, a re-pointed job runs what matches in the other repository,
  except a PR whose number had used up its attempts in the old one (they are counted by event id,
  which does not name the repository). A changed `match.author` or trusted author does not run a handled PR again.
- A row without the new facts counts, so the update itself takes no baseline.
- Every row with a watermark says how it was read, also the one written during a quota wait.

## Log

- **2026-12-24**: found by the second review of the change for issue
  [110](110-github-facts-module.md) (the repository) and by the third (`match` and the trusted
  authors).
- **2026-12-28**: opened, the gate is in `main`.
- **2026-12-28**: in progress, built by hand and not by the nightly pipeline.
- **2026-12-28**: done. The first design took a baseline for every change and query. A PR query has
  none, so it would have run every matching PR again: it now starts afresh only for another
  repository or query. `match.author` keeps its letter case in the comparison, and a quiet poll may
  write one row.
