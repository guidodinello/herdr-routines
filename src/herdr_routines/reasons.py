"""Why a run ended or did not start, and what follows from it (issue 113).

A reason is a fixed name. Its `Rule` says whether `retry_on` may name it, what a `failed`
row uses up, and what it leaves owed. No other module keeps a list of
reasons for those questions: it asks here.

Rows and reports are read back as whatever text they hold, so every question takes any
object and never raises. An unknown reason is recorded as it is and gets the default rule.
"""

from dataclasses import dataclass
from typing import Final, Literal, NewType

Reason = Literal[
    # before an agent starts
    "clone_failed",
    "repo_sync_failed",
    "repo_detection_failed",
    "report_dir_creation_failed",
    "review_file_cleanup_failed",
    "worktree_creation_failed",
    "worktree_reuse_not_clean",
    "worktree_failed",
    "pane_creation_failed",
    "agent_start_failed",
    "agent_not_interactive",
    "tmp_full",
    "gh_auth_missing",
    "pr_list_failed",
    "search_failed",
    "selector_failed",
    "launch_failed",
    # an agent ran
    "agent_prompt_failed",
    "quota_exhausted",
    "blocked",
    "unsettled_status_unrecognized",
    "no_report",
    # what the gates found
    "gate_failed",
    "gate_ci_failed",
    "target_undeclared",
    "review_verification_failed",
    "review_not_posted",
    "verify_failed:review_posted",
    "review_file_invalid",
    "review_post_failed",
    "review_post_not_attempted",
    "worker_left_uncommitted_changes",
    "worker_pushed_nothing",
    "worker_verification_failed",
    "worktree_unknown",
    "report_unreadable",
    "report_empty",
    "report_literal_escapes",
    # audit
    "audit_command_failed",
    "findings_manifest_invalid",
    "ledger_corrupt",
    # nothing to do, or not started
    "no_target",
    "no_feature",
    "max_attempts_exceeded",
    "launch_limit_reached",
    "pr_head_unknown",
    "invalid_head_ref",
    "head_ref_check_failed",
    "agent_live",
    "agent_name_live",
    "already_running",
    "dispatch_in_flight",
    "checkout_busy",
    "quota_wait",
    "collapsed_earlier_occurrences",
    "outside_catch_up_window",
    # the tick's own rows
    "retry_pending",
    "retry_dropped",
    "fallback_retry",
    "event_baseline",
    "event_poll",
    "github_event_poll_failed",
    "stale_running_record",
    "unexpected_error",
    # the pipeline
    "partial_deadline",
    "origin_unresolvable",
    "state_unreadable",
    "state_write_failed",
    "spec_unreadable",
    "issues_unreadable",
    "stage_models_unverifiable",
    "stage_model_unavailable",
    "worktree_setup_failed",
    "stage_base_unreadable",
    "stage_base_missing",
    "prompt_file_missing",
    "prompt_unreadable",
    "prompt_placeholder_unresolved",
    "review_feedback_unavailable",
    "ci_status_unavailable",
    "ci_check_missing",
    "ci_check_failed",
    "resume_session_missing",
    "session_id_unreadable",
    "stage_pane_creation_failed",
    "stage_agent_start_failed",
    "stage_agent_not_interactive",
    "stage_prompt_failed",
    "stage_blocked",
    "subagent_wait_timeout",
    "interrupted_unknown",
    "issue_flip_failed",
    "pr_preflight_failed",
    "named_test_removed",
    "issue_not_done",
    "sweep_failed",
    "named_test_read_failed",
    "gate_3_diff_failed",
    "push_failed",
    "pr_create_failed",
    "resume_failed",
    "stage_independence_unverified",
    "watchdog_killed",
    "orchestrator_failed",
    "outcome_marker_missing",
    "outcome_marker_unrecognized",
]

# Which messages a job's `notify_policy` lets through (issue 009).
NotifyKind = Literal["progress", "success", "failure", "finding"]

# Text that is not one of the fixed names: built at run time (`verify_failed:<gate>`), or
# written by another version of this tool.
ReasonText = NewType("ReasonText", str)


@dataclass(frozen=True, slots=True)
class Rule:
    """What follows from a reason."""

    # May `retry_on` name it, and is it there when a job leaves `retry_on` out.
    retry: Literal["never", "opt_in", "default"] = "never"
    # What a `failed` row of a PR or an event uses up. A launch is free of a fix attempt
    # only when herdr never reported the agent (issue 121). `herdr agent start` returns once
    # it detected the agent's process: `agent_start_failed` is that call failing, a missing
    # binary included, while `agent_not_interactive` comes after it returned. A reason that
    # cannot tell the two apart costs a fix attempt.
    spends: Literal["fix_attempt", "launch", "nothing"] = "fix_attempt"
    # A `failed` row uses up a review target's attempt.
    review_attempt: bool = False
    # What a row with this reason leaves as it was: a pending retry ("retry"), or the cron
    # occurrence and so also a pending retry ("occurrence").
    owed: Literal["nothing", "retry", "occurrence"] = "nothing"
    # The message of an ending with this reason, in place of the one its state implies.
    kind: NotifyKind | None = None


_DEFAULT: Final = Rule()
# Only a reason from before an agent starts is retried unless a job says otherwise: an agent
# that ran could have posted a review or pushed to a PR.
_BEFORE_AGENT: Final = Rule(retry="default", spends="launch")
_OPT_IN: Final = Rule(retry="opt_in")
# The agent ran, or may have posted: a review target's attempt is spent.
_REVIEWED: Final = Rule(review_attempt=True)
# Contention, or a wait: the occurrence is still owed, and the run that serves it consumes it.
_STILL_OWED: Final = Rule(owed="occurrence")

_RULES: Final[dict[Reason, Rule]] = {
    "clone_failed": _BEFORE_AGENT,
    "repo_sync_failed": _BEFORE_AGENT,
    "repo_detection_failed": _DEFAULT,
    "report_dir_creation_failed": _BEFORE_AGENT,
    "review_file_cleanup_failed": _DEFAULT,
    "worktree_creation_failed": Rule(spends="launch"),
    # A refusal to reuse a dirty worktree (issue 070) spends no attempt. One written as
    # `failed` by older code stops counting too.
    "worktree_reuse_not_clean": Rule(spends="nothing"),
    "worktree_failed": _DEFAULT,
    "pane_creation_failed": _BEFORE_AGENT,
    "agent_start_failed": _BEFORE_AGENT,
    "agent_not_interactive": _OPT_IN,
    "tmp_full": _OPT_IN,
    "gh_auth_missing": _DEFAULT,
    "pr_list_failed": _DEFAULT,
    "search_failed": _DEFAULT,
    "selector_failed": _DEFAULT,
    # A pipeline's unit, or a gated run in which a launch failed and no agent started.
    "launch_failed": _DEFAULT,
    "agent_prompt_failed": _OPT_IN,
    # A quota wall must not walk a PR or an event to max_attempts_exceeded (issue 105).
    # Walls from before it were not recorded as such, so their attempts stay spent.
    "quota_exhausted": Rule(retry="opt_in", spends="nothing"),
    "blocked": Rule(retry="opt_in", review_attempt=True),
    "unsettled_status_unrecognized": _REVIEWED,
    "no_report": Rule(retry="opt_in", review_attempt=True),
    "gate_failed": _DEFAULT,
    "gate_ci_failed": _DEFAULT,
    "target_undeclared": _DEFAULT,
    # `review_not_posted` and `review_verification_failed` are also what the review-only
    # dispatch recorded (issue 055), so they stay counted for the history on disk.
    "review_verification_failed": _REVIEWED,
    "review_not_posted": _REVIEWED,
    "verify_failed:review_posted": _REVIEWED,
    "review_file_invalid": _REVIEWED,
    "review_post_failed": _REVIEWED,
    # Code could not read the PR, so it never sent the review.
    "review_post_not_attempted": _DEFAULT,
    "worker_left_uncommitted_changes": _DEFAULT,
    "worker_pushed_nothing": _DEFAULT,
    "worker_verification_failed": _DEFAULT,
    "worktree_unknown": _DEFAULT,
    "report_unreadable": _DEFAULT,
    "report_empty": _DEFAULT,
    "report_literal_escapes": _DEFAULT,
    "audit_command_failed": _DEFAULT,
    "findings_manifest_invalid": _DEFAULT,
    "ledger_corrupt": _DEFAULT,
    # A selector with nothing to pick is news only for `notify_policy: always`.
    "no_target": Rule(kind="progress"),
    "no_feature": _DEFAULT,
    # A skip, and a failure all the same: a person has to look at it (issue 105).
    "max_attempts_exceeded": Rule(kind="failure"),
    # Only on the `skipped` row of a PR or an event (`auto_fix.launch_queue`), and
    # `Run.progress` tells that as a failure by itself.
    "launch_limit_reached": _DEFAULT,
    "pr_head_unknown": _DEFAULT,
    "invalid_head_ref": _DEFAULT,
    "head_ref_check_failed": Rule(spends="launch"),
    "agent_live": _DEFAULT,
    # Keeps a pending retry, but unlike the other skips it does consume the cron occurrence.
    "agent_name_live": Rule(owed="retry"),
    "already_running": _DEFAULT,
    "dispatch_in_flight": _STILL_OWED,
    "checkout_busy": _STILL_OWED,
    "quota_wait": _STILL_OWED,
    "collapsed_earlier_occurrences": _STILL_OWED,
    "outside_catch_up_window": _DEFAULT,
    "retry_pending": _DEFAULT,
    # The one row that leaves the occurrence owed and still ends the pending retry
    # (`retry.pending_retry`).
    "retry_dropped": _STILL_OWED,
    "fallback_retry": _DEFAULT,
    "event_baseline": _DEFAULT,
    "event_poll": _DEFAULT,
    "github_event_poll_failed": _DEFAULT,
    "stale_running_record": _DEFAULT,
    "unexpected_error": _DEFAULT,
    "partial_deadline": _DEFAULT,
    "origin_unresolvable": _DEFAULT,
    "state_unreadable": _DEFAULT,
    "state_write_failed": _DEFAULT,
    "spec_unreadable": _DEFAULT,
    "issues_unreadable": _DEFAULT,
    "stage_models_unverifiable": _DEFAULT,
    "stage_model_unavailable": _DEFAULT,
    "worktree_setup_failed": _DEFAULT,
    "stage_base_unreadable": _DEFAULT,
    "stage_base_missing": _DEFAULT,
    "prompt_file_missing": _DEFAULT,
    "prompt_unreadable": _DEFAULT,
    "prompt_placeholder_unresolved": _DEFAULT,
    "review_feedback_unavailable": _DEFAULT,
    "ci_status_unavailable": _DEFAULT,
    "ci_check_missing": _DEFAULT,
    "ci_check_failed": _DEFAULT,
    "resume_session_missing": _DEFAULT,
    "session_id_unreadable": _DEFAULT,
    # A pipeline stage's own start failures. Not the names above: those are retried by
    # default, and a relaunch after a stage has pushed would redo the whole run.
    "stage_pane_creation_failed": _DEFAULT,
    "stage_agent_start_failed": _DEFAULT,
    "stage_agent_not_interactive": _DEFAULT,
    "stage_prompt_failed": _DEFAULT,
    "stage_blocked": _DEFAULT,
    "subagent_wait_timeout": _DEFAULT,
    "interrupted_unknown": _DEFAULT,
    "issue_flip_failed": _DEFAULT,
    "pr_preflight_failed": _DEFAULT,
    "named_test_removed": _DEFAULT,
    "issue_not_done": _DEFAULT,
    "sweep_failed": _DEFAULT,
    "named_test_read_failed": _DEFAULT,
    "gate_3_diff_failed": _DEFAULT,
    "push_failed": _DEFAULT,
    "pr_create_failed": _DEFAULT,
    "resume_failed": _DEFAULT,
    "stage_independence_unverified": _DEFAULT,
    "watchdog_killed": _DEFAULT,
    "orchestrator_failed": _DEFAULT,
    "outcome_marker_missing": _DEFAULT,
    "outcome_marker_unrecognized": _DEFAULT,
}

_BY_TEXT: Final[dict[str, Rule]] = dict(_RULES.items())
# Names built at run time whose rule is not the default one. The other families
# (`verify_failed:`, `gate_<n>_failed`, `stage_sessions_invalid_<n>`) take the default.
_FAMILIES: Final[tuple[tuple[str, Rule], ...]] = (("unsettled_status_", _REVIEWED),)


def rule(reason: object) -> Rule:
    """The rule of a reason read from a row or a report. Never raises. Unknown text, None
    and non-strings get `Rule()`: never retried, counted as each budget counts today."""
    if not isinstance(reason, str):
        return _DEFAULT
    if (found := _BY_TEXT.get(reason)) is not None:
        return found
    return next(
        (found for prefix, found in _FAMILIES if reason.startswith(prefix)), _DEFAULT
    )


def uses_fix_attempt(state: str, reason: object) -> bool:
    """Whether a row in this state used up one of a PR's or an event's fix attempts. A
    skip never does: the tick writes one each time a PR is over its budget, and counting
    them would abandon a PR that was fixed and broke again."""
    return state == "done" or (
        state == "failed" and rule(reason).spends == "fix_attempt"
    )


def failed_to_launch(state: str, reason: object) -> bool:
    """Whether a row about a PR or an event is a launch that surely started no agent. It
    uses up no fix attempt, and has a limit of its own (`auto_fix.launch_queue`)."""
    return state == "failed" and rule(reason).spends == "launch"


def uses_review_attempt(state: str, reason: object) -> bool:
    """Whether a row in this state used up one of a review target's attempts. A failure
    before the agent ran does not: with the default budget of 1 it would exclude the PR
    for good."""
    return state in ("done", "interrupted_unknown") or (
        state == "failed" and rule(reason).review_attempt
    )


def retryable() -> frozenset[str]:
    """Every reason `retry_on` may name."""
    return frozenset(name for name, found in _RULES.items() if found.retry != "never")


def retried_by_default() -> frozenset[str]:
    """What `retry_on` is when a job leaves it out."""
    return frozenset(name for name, found in _RULES.items() if found.retry == "default")
