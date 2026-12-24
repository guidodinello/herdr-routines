---
id: "106"
title: "`babysit-prs` cannot see failed GitHub Actions checks"
status: done
priority: high
area: pipeline
---

## Description

GitHub reports two shapes of check. A commit status has a `state`. A GitHub Actions check has a
`status` and a `conclusion`, and no `state`. `auto_fix._has_ci_failure` and
`auto_fix.fetch_failing_checks` read only `state`, so a PR with red CI and no unresolved thread
looks healthy to `babysit-prs`, and the fix prompt says "(no failing checks found)". It has been
like this since the job was added (PR #50). `gates.evaluate_ci_checks` reads both shapes.

None of the 786 checks on the last 150 PRs has a `state`. PR #319 had red CI, and
`_has_ci_failure` returns `False` for it. The tests pass because their fake checks are
`{"state": "FAILURE"}`, a shape this repo never gets.

Stage 7 has the same kind of disagreement. Gate 7 wants a reply on every unresolved thread from a
trusted author, but the stage is not given threads that are outdated or whose first comment has no
text. A run can fail for not answering a thread it was never shown. The PR fix worker is given
outdated threads.

## Acceptance

- One function reads a check's outcome in both shapes, and `auto_fix` and `gates` both use it.
- `babysit-prs` starts a fix worker for a PR whose only problem is a failed Actions check, and the
  prompt names that check. A check that is still running is not a failure.
- Stage 7 is given every unresolved thread from a trusted author, outdated ones included.
- Gate 7's reply check covers exactly the threads the stage was given, by id. The stage's own push
  can make them outdated, so the gate must not filter on `isOutdated`. An unresolved `[blocking]`
  thread from a trusted author fails the gate whether the stage was given it or not.
- Fixtures use real `statusCheckRollup` entries: one Actions check and one commit status.

## Log

- **2026-12-24**: filed from the architecture review of `b774ebb`.
- **2026-12-24**: fixed. One reader (`auto_fix.check_outcome`) serves `babysit-prs` and the
  gates. FAILURE, ERROR, TIMED_OUT and STARTUP_FAILURE fail; CANCELLED, STALE and
  ACTION_REQUIRED are tolerated. `babysit-prs` acts on a failed check while others still run.
  A thread with no text is given to stage 7 as `(no text)`. Gate 7 wants a reply on every
  thread stage 7 was given, one resolved without a reply included. The pipeline now tells stage
  7 about failed checks, and a PR still red on the commit it left on origin ends the run
  `failed` (`gate_ci_failed`); checks that cannot be confirmed are a report line. Check names
  are cut to one short line and only Actions run URLs reach a prompt. Both CI waits end at
  the run's deadline. `babysit-prs` leaves a PR alone while its pipeline run is still working
  on it: no worker, no attempt spent and no history row.
