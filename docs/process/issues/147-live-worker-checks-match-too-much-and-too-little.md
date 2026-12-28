---
id: "147"
title: "The checks for a live worker mix up PR 7 and PR 70, and miss an idle one"
status: blocked
priority: medium
area: reliability
gate: "A person opens it: found while building or reviewing issues 128 and 135, not scheduled yet"
---

## Description

Before a worker starts, `dispatch_common._pr_worker_is_live` looks for one that is still at work on the PR.

- **It matches too much.** It compares the start of the agent's name, and `rt-<job>-pr7` is also the start of
  `rt-<job>-pr70-...`. While a worker of PR 70 is live, PR 7 is passed over, with no row that says so.
- **It may match too little.** It counts only `LIVE_AGENT_STATUSES`, and so does `_live_review_agent_exists`. An
  agent of a killed tick that waits for an answer (`idle` or `blocked`) does not hold back a second worker.

## Design

Match the PR number as a whole: the name is the prefix, or the prefix and a `-`. Mind the names that
`build_worker_agent_name` cuts at 32 characters. The second point needs a decision first: such an agent can
stay for days, so holding the PR back for it must have an end or tell somebody.

## Acceptance

- Through the tick: with a live worker on PR 70, a worker for PR 7 starts.
- A live worker on PR 7 still holds back a second one, also for a job with a long name.
- The decision about `idle` and `blocked` agents is written here.

## Log

- **2026-12-28**: found by the planner of issue 128. Read from the code.
