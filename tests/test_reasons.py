"""The reason registry (issue 113): every fixed reason has one rule, and text this version
does not know is taken as it is."""

from typing import get_args

import pytest

from herdr_routines import reasons


def test_every_reason_has_a_rule() -> None:
    assert set(reasons._RULES) == set(get_args(reasons.Reason))


@pytest.mark.parametrize("reason", ["from_a_later_version", None, 7, ["a list"]])
def test_an_unknown_reason_gets_the_default_rule(reason: object) -> None:
    assert reasons.rule(reason) == reasons.Rule()


def test_a_reason_built_at_run_time_keeps_its_familys_rule() -> None:
    assert reasons.uses_review_attempt("failed", "unsettled_status_working")
    assert not reasons.uses_review_attempt("failed", "verify_failed:report_wellformed")
    assert reasons.uses_review_attempt("failed", "verify_failed:review_posted")


@pytest.mark.parametrize(
    ("state", "reason", "fix", "review"),
    [
        ("done", None, True, True),
        ("skipped", "max_attempts_exceeded", False, False),
        ("interrupted_unknown", "unsettled_status_unknown", False, True),
        ("failed", "clone_failed", False, False),
        ("failed", "quota_exhausted", False, False),
        ("failed", "worktree_reuse_not_clean", False, False),
        ("failed", "no_report", True, True),
        ("failed", "from_a_later_version", True, False),
    ],
)
def test_which_rows_use_up_an_attempt(
    state: str, reason: str | None, fix: bool, review: bool
) -> None:
    assert reasons.uses_fix_attempt(state, reason) is fix
    assert reasons.uses_review_attempt(state, reason) is review


def test_only_a_reason_from_before_herdr_reported_an_agent_is_a_failed_launch() -> None:
    """Issue 121: any other one, `agent_not_interactive` first, costs a fix attempt."""
    names = [
        *get_args(reasons.Reason),
        "unsettled_status_working",
        "from_a_later_version",
    ]

    assert {n for n in names if reasons.failed_to_launch("failed", n)} == {
        "clone_failed",
        "repo_sync_failed",
        "report_dir_creation_failed",
        "worktree_creation_failed",
        "head_ref_check_failed",
        "pane_creation_failed",
        "agent_start_failed",
    }
    assert not reasons.failed_to_launch("skipped", "agent_start_failed")
