---
id: "128"
title: "A PR or review worker that gets the tick killed uses up no attempt"
status: done
priority: medium
area: reliability
---

## Description

`max_attempts_per_target` counts a target's `done` and `failed` rows. A worker whose tick is killed
leaves neither, so a target whose worker kills the tick every time is started again without end. Issue
[125](125-polled-event-run-leaves-no-trace.md) fixed this for events. It is still so for:

- **PR jobs**: history says nothing about a PR before its worker starts.
- **Review targets**: the `running` row of a target names it, but `attempt_count_for_target` does not
  count it. The `stale_running_record` ending would count, but copies only the event of a run
  (`retry.dispatched_occurrence`), not its target.

## Design

The rule of issue 125: a `running` row that names the target is written just before each worker starts,
and counts as an attempt until the worker's own result, in the same run, takes its place. One function
counts for PRs, events and review targets (`auto_fix._attempt_rows`). They differ only in the history
field that names the target and in the rule for a result (`uses_fix_attempt` or `uses_review_attempt`).
A run that raises after its worker started uses one up too.

The PR flow writes that row once the worktree is ready, so a refused worktree, an unknown head or a live
agent costs nothing. The row also names the worktree: edits that a killed worker leaves in a tree that
was reported dirty before, and cleaned since, are news.

When the killed worker was the PR's last attempt, no later run looks at that worktree. So the one message
that says the PR is out of attempts also names the tree, if it has uncommitted changes that nobody was told
of. With a clean tree, or one that is gone or that git cannot read, the message is the same as before.
Events do not do this: their `running` row names no worktree.

A PR out of attempts was already reported once. A review target was not, so the review flow now sends one
message when the last attempt of a spent target never got a result. It goes out before the run's workers
start, because one of them may kill that run too. No other spent target is told of. A posted review is out
of attempts as well, and is no news. A review that failed by itself is told of when its run finishes, so
a later kill in that same run loses it.

With the default budget of 1, one reboot during a review means that PR is not reviewed again. A person's
run skips it as well. The way back is a higher `max_attempts_per_target` in the job file, which the message
says. A review that had been posted before the kill is still stopped by its marker then.

Review rows on disk from before count too: a target whose last worker was killed can be out of attempts at
the deploy, and gets the message on the first run.

## Acceptance

Through the tick, for a PR and for a review target:

- A worker that kills every tick is started `max_attempts_per_target` times, then a person is told once and
  later runs are quiet.
- A run is killed during its second worker: the first target keeps its result, the second has used up
  one attempt.
- A quota wall and a launch that started no agent still cost nothing, and a normal failure costs one
  attempt, never two.
- A killed worker whose agent is still working gets no second one beside it.
- Edits that the killed last worker of a PR left are named once, in the message that says the PR is out of
  attempts. A worktree that is gone or that git cannot read does not hold back the other PRs.
- A review that was posted, or that failed by itself, sends no message about being out of attempts.

## Log

- **2026-12-28**: found by the planner of issue 125. Read from the code.
- **2026-12-28**: done. A killed review uses up its attempt, also with a budget of 1, and only a killed last
  attempt is told of. `target: base` jobs and audits did not change.
