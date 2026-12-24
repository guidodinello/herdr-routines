# herdr-routines

Scheduled jobs that run unattended coding agents against git repositories and their pull
requests on GitHub.

## Language

**Job**:
One piece of work declared in a job file, fired by a cron, an event or a request.
_Avoid_: task, routine (which is one kind of **Job**)

**Job key**:
A setting a job file may give for its **Job**.
_Avoid_: field, option

**Shared default**:
A value in `defaults.yaml` that every **Job** inherits unless it sets its own.
_Avoid_: global setting

**Config finding**:
One error or warning `validate` reports about a loaded config.
_Avoid_: problem, lint

**Occurrence**:
A time a **Job**'s cron names for it to run.
_Avoid_: slot, firing

**Owed occurrence**:
An **Occurrence** that no run has served yet.
_Avoid_: pending run, backlog

**Off-schedule run**:
A run started by a person, an event or a request, which serves no **Occurrence**.
_Avoid_: manual run (which is one kind)

**Open run**:
A run with no **Ending** yet, however old it is.
_Avoid_: active run, running run

**Run limit**:
How long one run of a **Job** may take before it is taken for dead.
_Avoid_: timeout, deadline

**Stale run**:
An **Open run** past its **Run limit**.
_Avoid_: stuck run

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

**Pipeline run**:
One execution of the pipeline's stages on one issue, in its own worktree and branch.
_Avoid_: night, pipeline job

**State file**:
The file in a **Pipeline run**'s worktree that records what the run is and how far it got.
_Avoid_: state blob, checkpoint

**Run report**:
The file that ends a **Pipeline run** and says its outcome.
_Avoid_: terminal report

**Run in flight**:
A **Pipeline run** with no **Run report** yet, which does not mean it is alive.
_Avoid_: running run, active run

**Passed stage**:
The last stage of a **Pipeline run** that passed its gate, which is where a resume starts.
_Avoid_: current stage

**Agent run**:
One agent in one pane, from start to close.
_Avoid_: session, attempt

**Quota wall**:
The model refusing to continue until its limit resets.
_Avoid_: rate limit, provider error

**Failure marker**:
Screen text that identifies a **Quota wall**.
_Avoid_: error string

**Settled**:
Said of an agent that stopped as `idle` or `done`.
_Avoid_: completed

**Fallback**:
A second attempt on another model after a **Quota wall**, and in the pipeline after any provider
error.
_Avoid_: retry

**Reason**:
Why a run ended or did not start, as a name that decides what follows.
_Avoid_: error, status

**Ending**:
The one history row that closes a run, followed by at most one message.
_Avoid_: result, terminal record

**Progress row**:
A row about one PR, target or event of a run, which does not end it.
_Avoid_: partial result

**Attempt**:
One try at a PR, event or review target that uses up its budget.
_Avoid_: retry, run

**Tail**:
The last screen of an **Agent run**, saved for diagnosis.
_Avoid_: log, transcript

## Relationships

- A **Job** takes each **Job key** it does not set from a **Shared default**, when that key may be one
- A **Job** has at most one **Open run**
- A PR has zero or more **Checks** and zero or more **Review threads**
- A **Review thread** has one **Root comment** and zero or more **Replies**
- **Root comments**, **Replies** and **Review summaries** are **Authored text**
- The **Viewer** is always a **Trusted author**
- A **Pipeline run** has one **State file** and at most one **Run report**
- An **Agent run** ends at most once on a **Quota wall**, and saves at most one **Tail**

## Example dialogue

> **Dev:** "The PR has a cancelled **Check**. Does a fix worker run?"
> **Domain expert:** "Not for that: it is not a **Failed check**. It runs if a **Trusted author**
> opened a **Review thread** that is still unresolved."
> **Dev:** "And a fork's PR with a **Failed check**?"
> **Domain expert:** "No: a fix worker only works on a **Same-repository PR**."

## Flagged ambiguities

- `dispatch_common.Occurrence` is one firing of a **Job** by any trigger, with its run id. An
  **Occurrence** is only a time its cron names.
