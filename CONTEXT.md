# herdr-routines

Scheduled jobs that run unattended coding agents against git repositories and their pull
requests on GitHub.

## Language

**Fact**:
Something read from GitHub, as this tool understands it rather than as GitHub spells it. A
**Fact** that could not be read is an error, never an empty one.
_Avoid_: payload, response

**Viewer**:
The GitHub account `gh` is logged in as when a run reads or writes GitHub.
_Avoid_: current user, bot user

**Trusted author**:
A login whose PRs and review feedback unattended agents act on: the **Viewer** and the
configured `trusted_review_authors`.
_Avoid_: allowed user, maintainer

**Authored text**:
Text somebody wrote on GitHub (a title, a comment, a review). Only a **Trusted author**'s
reaches an unattended agent's prompt, or that of the author a job's `match.author` names.
_Avoid_: user input, content

**Check**:
One result GitHub reports for a commit, either a check run (from GitHub Actions or another
app) or a commit status.
_Avoid_: CI job, status

**Check outcome**:
What a finished **Check** concluded. A running **Check** has none.
_Avoid_: state, conclusion

**Failed check**:
A finished **Check** whose outcome means the code is at fault (`FAILURE`, `ERROR`,
`TIMED_OUT` or `STARTUP_FAILURE`), so a cancelled one is not.
_Avoid_: red check, broken build

**Review thread**:
An inline conversation on a PR, opened by a root comment and either resolved or unresolved.
_Avoid_: discussion

**Root comment**:
The comment that opens a **Review thread**. Its author is whose feedback the thread carries.
_Avoid_: first comment, parent

**Reply**:
A comment added to a **Review thread** after its root comment.
_Avoid_: answer, response

**Review summary**:
The text of a whole review, as opposed to its inline comments.
_Avoid_: review comment

**Review feedback**:
A PR's **Review threads** and **Review summaries** together.
_Avoid_: comments, reviews

**Same-repository PR**:
A PR whose head branch GitHub explicitly places in the repository the PR targets.
_Avoid_: internal PR

## Relationships

- A PR has zero or more **Checks** and zero or more **Review threads**
- A **Review thread** has one **Root comment** and zero or more **Replies**
- **Root comments**, **Replies** and **Review summaries** are **Authored text**
- The **Viewer** is always a **Trusted author**

## Example dialogue

> **Dev:** "The PR has a cancelled **Check**. Does a fix worker run?"
> **Domain expert:** "Not for that: it is not a **Failed check**. It runs if a **Trusted author**
> opened a **Review thread** that is still unresolved."
> **Dev:** "And a fork's PR with a **Failed check**?"
> **Domain expert:** "No: a fix worker only works on a **Same-repository PR**."
