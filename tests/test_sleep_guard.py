"""The guard in `conftest.py` that keeps a test from waiting for real. If it stopped
working nothing else would fail: the other tests would still pass, only slowly."""

import time
from unittest.mock import create_autospec

import pytest

from herdr_routines.auto_fix import GhClient
from herdr_routines.gates import run_ci_gate


def test_a_long_sleep_fails_the_test() -> None:
    with pytest.raises(pytest.fail.Exception, match="slept 30 s for real"):
        time.sleep(30)


def test_a_sleep_bound_as_a_default_argument_is_guarded() -> None:
    """`run_ci_gate` declares `sleep=time.sleep`, which is bound at import."""
    gh = create_autospec(GhClient, instance=True)
    gh.pr_view.return_value = {
        "statusCheckRollup": [{"name": "Tests", "status": "IN_PROGRESS"}]
    }

    with pytest.raises(pytest.fail.Exception, match="for real"):
        run_ci_gate(
            gh, owner="owner", repo="repo", pr=1, timeout_s=1.0, poll_interval_s=1.0
        )
