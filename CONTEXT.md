# herdr-routines

Scheduled jobs that run unattended coding agents against git repositories and their pull
requests on GitHub.

## Language

**Viewer**:
The GitHub account `gh` is logged in as when a run reads or writes GitHub.
_Avoid_: current user, bot user

**Trusted author**:
A login whose PRs and review feedback unattended agents act on: the **Viewer** and the
configured `trusted_review_authors`.
_Avoid_: allowed user, maintainer

**Check**:
One result GitHub reports for a commit, either a GitHub Actions check run or a commit status.
_Avoid_: CI job, status

**Failed check**:
A finished **Check** whose outcome means the code is at fault (`FAILURE`, `ERROR`,
`TIMED_OUT` or `STARTUP_FAILURE`), so a cancelled one is not.
_Avoid_: red check, broken build

**Review thread**:
An inline conversation on a PR, opened by a root comment and either resolved or unresolved.
_Avoid_: discussion

**Reply**:
A comment added to a **Review thread** after its root comment.
_Avoid_: answer, response

**Review summary**:
The text of a whole review, as opposed to its inline comments.
_Avoid_: review comment

**Same-repository PR**:
A PR whose head branch GitHub explicitly places in the repository the PR targets.
_Avoid_: internal PR

## Relationships

- A PR has zero or more **Checks** and zero or more **Review threads**
- A **Review thread** has one root comment and zero or more **Replies**
- The **Viewer** is always a **Trusted author**

## Example dialogue

> **Dev:** "The PR has a cancelled **Check**. Does a fix worker run?"
> **Domain expert:** "Not for that: it is not a **Failed check**. It runs if a **Trusted author**
> opened a **Review thread** that is still unresolved."
> **Dev:** "And a fork's PR with a **Failed check**?"
> **Domain expert:** "No: a fix worker only works on a **Same-repository PR**."
