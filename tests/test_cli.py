"""Tests for the CLI's commands (not the full argparse plumbing — see docs/plan-v1.md §7).
Covers what `validate` prints and returns (its rules are in test_validate.py) and `tick`'s
exit code (must go non-zero when a job's run genuinely fails, so systemd marks the unit
"failed" rather than always reporting success).
"""

import argparse
import json
import os
import re
import subprocess
import sys
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from herdr_routines import cli, tick
from herdr_routines.cli import default_log_path
from herdr_routines.config import Job
from herdr_routines.github import GitHubError
from herdr_routines.history import HistoryRecord, append, read_job, rolled_path
from herdr_routines.repos import CheckoutBusy
from herdr_routines.runner import (
    RunOutcome,
)
from herdr_routines.tick import TickOutcome
from tests.dispatch_modules import patch_dispatch
from tests.fake_github import FakeGitHub
from tests.test_review_scan import ReviewGh, _already_posted, _pr
from tests.test_scheduled import event_job_yaml


def test_default_log_path_honors_state_dir_env_var(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HERDR_PLUGIN_STATE_DIR", str(tmp_path / "state"))
    assert default_log_path() == tmp_path / "state" / "herdr-routines.log"


def test_default_log_path_falls_back_to_local_state_home(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("HERDR_PLUGIN_STATE_DIR", raising=False)
    assert default_log_path() == (
        Path.home() / ".local" / "state" / "herdr-routines" / "herdr-routines.log"
    )


def _validate_argv(config_path: Path, tmp_path: Path) -> list[str]:
    unit = tmp_path / "does-not-exist.service"
    return ["--config", str(config_path), "validate", "--systemd-unit", str(unit)]


def _write_worktree_job_config(tmp_path: Path, repo: Path) -> Path:
    config_path = tmp_path / "jobs.yaml"
    config_path.write_text(
        f"version: 1\n"
        f"jobs:\n"
        f"  - name: a\n"
        f"    cron: '0 3 * * *'\n"
        f"    repo: {repo}\n"
        f"    workspace: worktree\n"
    )
    return config_path


def _prepare_tick_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: TickOutcome
) -> None:
    monkeypatch.setattr(cli, "default_config_path", lambda: tmp_path / "jobs.yaml")
    (tmp_path / "jobs.yaml").write_text("version: 1\njobs: []\n")
    monkeypatch.setattr(cli, "default_history_path", lambda: tmp_path / "history.jsonl")
    monkeypatch.setattr(cli, "default_lock_path", lambda: tmp_path / "tick.lock")
    monkeypatch.setattr(cli, "run_tick", lambda *args, **kwargs: outcome)


def test_cmd_tick_exits_zero_when_no_job_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _prepare_tick_cli(
        tmp_path, monkeypatch, TickOutcome(summaries=("a: done",), any_job_failed=False)
    )
    assert cli.main(["tick"]) == 0


def test_cmd_tick_exits_nonzero_when_a_job_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression: `_cmd_tick` used to always `return 0`, even when a job's run genuinely
    failed (verified 3x on the Pi with the herdr server killed mid-run) — contradicting
    deploy/README.md's claim that the systemd unit goes "failed" in that case."""
    _prepare_tick_cli(
        tmp_path,
        monkeypatch,
        TickOutcome(summaries=("a: failed (agent_start_failed)",), any_job_failed=True),
    )
    assert cli.main(["tick"]) != 0


def test_main_configures_logging_before_parsing_args(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[Path | None, object]] = []
    monkeypatch.setattr(
        cli,
        "init_logging",
        lambda log_file=None, stream=None, **_: calls.append((log_file, stream)),
    )
    monkeypatch.setattr(
        cli, "default_log_path", lambda: tmp_path / "herdr-routines.log"
    )
    monkeypatch.setattr(cli, "default_config_path", lambda: tmp_path / "jobs.yaml")
    (tmp_path / "jobs.yaml").write_text("version: 1\njobs: []\n")

    cli.main(["status"])

    # stderr keeps stdout clean for the --json commands
    assert calls == [(tmp_path / "herdr-routines.log", sys.stderr)]


# -- jobs.d directory layout CLI tests (spec 20260831T012350Z) ------------------------------------


def _make_jobs_d(tmp_path: Path, files: dict[str, str]) -> Path:
    """Create a jobs.d/ directory with the given filename->content mapping."""
    jobs_dir = tmp_path / "jobs.d"
    jobs_dir.mkdir()
    for name, content in files.items():
        (jobs_dir / name).write_text(content)
    return jobs_dir


def test_cli_validate_scheduled_ps_history_directory_layout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Acceptance 4: validate/status/scheduled/ps/history all work against directory
    layout via new directory loader (--config dir, no jobs.yaml hard-code left in src/)."""
    from herdr_routines import cli
    from herdr_routines.config_file import load_config

    repo = tmp_path / "repo"
    repo.mkdir(parents=True)
    (repo / ".git").mkdir()

    jobs_dir = _make_jobs_d(
        tmp_path,
        {
            "defaults.yaml": "agent_kind: opencode\n",
            "test-job.yaml": (
                f"name: test-job\n"
                f"cron: '0 3 * * *'\n"
                f"repo: {repo}\n"
                f"workspace: worktree\n"
                f"prompt: Write findings to $ROUTINE_REPORT.\n"
            ),
        },
    )

    # validate works against directory layout
    assert cli.main(_validate_argv(jobs_dir, tmp_path)) == 0
    out = capsys.readouterr()
    assert "ok: 1 job(s) valid" in out.out

    # status works against directory layout
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    monkeypatch.setenv("HERDR_PLUGIN_STATE_DIR", str(state_dir))
    monkeypatch.setattr(cli, "default_config_path", lambda: jobs_dir)
    monkeypatch.setattr(
        cli, "default_history_path", lambda: state_dir / "history.jsonl"
    )
    monkeypatch.setattr(cli, "default_lock_path", lambda: state_dir / "tick.lock")
    assert cli.main(["status"]) == 0
    assert "test-job" in capsys.readouterr().out

    # scheduled works against directory layout
    assert cli.main(["scheduled"]) == 0
    assert "test-job" in capsys.readouterr().out

    # history works against directory layout (reads history.jsonl, not config)
    assert cli.main(["history", "test-job"]) == 0

    # load_config works with --config pointing to directory
    cfg = load_config(jobs_dir)
    assert len(cfg.jobs) == 1
    assert cfg.jobs[0].name == "test-job"
    assert cfg.jobs[0].agent_kind == "opencode"  # from defaults.yaml


# -- kind: pipeline `run --run-id` (issue 026 AC #11) --------------------------------


def _write_pipeline_job_config(tmp_path: Path, repo: Path) -> Path:
    config_path = tmp_path / "jobs.yaml"
    config_path.write_text(
        f"version: 1\n"
        f"jobs:\n"
        f"  - name: nightly-pipeline\n"
        f"    cron: '0 2 * * *'\n"
        f"    repo: {repo}\n"
        f"    kind: pipeline\n"
        f"    prompt_file: docs/pipeline/orchestrator-prompt.md\n"
        f"    deadline_ms: 25200000\n"
    )
    return config_path


def test_cmd_run_pipeline_dry_run_prints_systemd_argv(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / "docs" / "pipeline").mkdir(parents=True)
    (repo / "docs" / "pipeline" / "orchestrator-prompt.md").write_text("do it\n")
    config_path = _write_pipeline_job_config(tmp_path, repo)
    monkeypatch.setattr(cli, "default_config_path", lambda: config_path)

    assert cli.main(["run", "nightly-pipeline", "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "systemd-run" in out
    argv = out.split()
    assert argv[argv.index("--repo-parent") + 1] == str(repo)
    # Left from the orchestrator agent: no caller passes these (issue 123).
    assert not {
        "--agent-name",
        "--agent-kind",
        "--model",
        "--prompt-file",
        "--wait-timeout-ms",
    } & set(argv)
    assert "--wait" not in argv  # tick must never block on the orchestrator


def test_cmd_run_pipeline_resume_uses_distinct_unit_name(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A resumed run (--run-id given) must not collide with a still-registered prior
    attempt's transient unit name."""
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / "docs" / "pipeline").mkdir(parents=True)
    (repo / "docs" / "pipeline" / "orchestrator-prompt.md").write_text("do it\n")
    config_path = _write_pipeline_job_config(tmp_path, repo)
    monkeypatch.setattr(cli, "default_config_path", lambda: config_path)

    assert (
        cli.main(
            ["run", "nightly-pipeline", "--run-id", "20260904T020000Z", "--dry-run"]
        )
        == 0
    )
    out = capsys.readouterr().out
    assert "--unit=herdr-pipeline-20260904T020000Z-r" in out
    assert "--run-id 20260904T020000Z" in out


def _git(*args: str) -> None:
    subprocess.run(["git", *args], capture_output=True, text=True, check=True)


def test_cmd_run_pipeline_with_a_run_id_launches_origins_launcher(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The launcher runs from the clone, and one older than this runner can refuse the
    flags it is given. `systemd-run` has returned 0 by then, so nobody would be told."""
    origin, work, clone = tmp_path / "origin.git", tmp_path / "work", tmp_path / "clone"
    _git("init", "--bare", "-b", "main", str(origin))
    _git("clone", str(origin), str(work))
    _git("-C", str(work), "checkout", "-B", "main")
    _git("-C", str(work), "config", "user.email", "test@example.com")
    _git("-C", str(work), "config", "user.name", "Test")
    script = Path("scripts") / "pipeline-launch.sh"
    (work / "scripts").mkdir()
    for version in ("old", "new"):
        (work / script).write_text(f"# {version}\n")
        _git("-C", str(work), "add", str(script))
        _git("-C", str(work), "commit", "-m", version)
        _git("-C", str(work), "push", "origin", "main")
        if version == "old":
            _git("clone", str(origin), str(clone))
    config_path = _write_pipeline_job_config(tmp_path, clone)
    monkeypatch.setattr(cli, "default_config_path", lambda: config_path)
    launched: list[str] = []

    def fake_launch(argv: list[str]) -> tuple[int, str, str]:
        launched.append(Path(argv[argv.index("/bin/bash") + 1]).read_text())
        return 0, "", ""

    monkeypatch.setattr(cli, "launch_pipeline", fake_launch)

    assert cli.main(["run", "nightly-pipeline", "--run-id", "20260904T020000Z"]) == 0

    assert launched == ["# new\n"]


@pytest.mark.parametrize(
    "error",
    [
        RuntimeError("git fetch failed"),
        OSError("disk is gone"),
        CheckoutBusy("checkout is locked by another dispatch"),
    ],
    ids=["sync_failed", "os_error", "checkout_busy"],
)
def test_cmd_run_pipeline_launches_nothing_when_the_clone_cannot_be_synced(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    error: Exception,
) -> None:
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    config_path = _write_pipeline_job_config(tmp_path, repo)
    monkeypatch.setattr(cli, "default_config_path", lambda: config_path)
    launched: list[list[str]] = []

    def fake_launch(argv: list[str]) -> tuple[int, str, str]:
        launched.append(argv)
        return 0, "", ""

    def fail_sync(job: Job) -> Path:
        raise error

    monkeypatch.setattr(cli, "launch_pipeline", fake_launch)
    monkeypatch.setattr(cli, "ensure_repo", fail_sync)

    assert cli.main(["run", "nightly-pipeline", "--run-id", "20260904T020000Z"]) == 1

    assert launched == []
    assert str(error) in caplog.text


def test_cmd_run_pipeline_never_calls_execute_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / "docs" / "pipeline").mkdir(parents=True)
    (repo / "docs" / "pipeline" / "orchestrator-prompt.md").write_text("do it\n")
    config_path = _write_pipeline_job_config(tmp_path, repo)
    monkeypatch.setattr(cli, "default_config_path", lambda: config_path)

    def fail_execute_run(*a, **kw):
        raise AssertionError("execute_run must never be called for kind: pipeline")

    patch_dispatch(monkeypatch, "execute_run", fail_execute_run)
    # The dispatch's live-agent guard queries herdr; give it a fake client so the test never
    # shells out to a real `herdr` binary (absent on CI, present on a dev machine).
    monkeypatch.setattr(cli, "HerdrClient", lambda: _NoLiveAgentsClient())

    launched: list[list[str]] = []

    def fake_launch(argv, **kw):
        launched.append(argv)
        return 0, "", ""

    patch_dispatch(monkeypatch, "launch_pipeline", fake_launch)
    patch_dispatch(monkeypatch, "ensure_repo", lambda job: job.repo)

    assert cli.main(["run", "nightly-pipeline"]) == 0
    assert len(launched) == 1


# ---------------------------------------------------------------------------
# Issue 018: Model selection per job beyond claude/opencode
# ---------------------------------------------------------------------------


def test_validate_rejects_model_for_unsupported_kind_as_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """validate reports model for unsupported kind as blocking error: (exit 1), not warning:."""
    jobs_dir = tmp_path / "jobs.d"
    jobs_dir.mkdir()
    (jobs_dir / "a.yaml").write_text(
        "name: a\ncron: '0 3 * * *'\nrepo: /repo/a\nagent_kind: gemini\nmodel: gemini-2.0\n"
    )
    assert cli.main(_validate_argv(jobs_dir, tmp_path)) == 1
    captured = capsys.readouterr()
    assert "error:" in captured.err
    assert "warning:" not in captured.err or captured.err.index("error:") < (
        captured.err.index("warning:")
        if "warning:" in captured.err
        else len(captured.err)
    )


# ---------------------------------------------------------------------------
# Issue 021: retention — `prune`
# ---------------------------------------------------------------------------


def _plant_report(reports: Path, name: str, *, age_days: float) -> Path:
    """A report file backdated by *age_days* — `prune` selects on mtime, so tests set it
    rather than sleeping."""
    path = reports / name
    path.write_text("report\n")
    stamp = time.time() - age_days * 86_400
    os.utime(path, (stamp, stamp))
    return path


def test_prune_reports_requires_yes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Acceptance 11: `prune reports --dry-run` lists candidates and deletes nothing, and
    `prune reports` with no mode at all exits non-zero with gc's refusal — *and* still prints
    the listing, because an operator cannot decide without seeing what they would lose. Same
    rc 2 and message shape as `gc --delete` without `--yes` (`gc.run_gc_delete`), so there is
    one refusal to learn and one message to grep for.

    Driven through `cli.main`, not the handler, so the argparse wiring is covered too: a
    `required=True` mode group here would exit 2 with a *usage* error instead, and the
    criterion is specifically the gc-style refusal. Hence the mutually-exclusive group is
    optional and the handler owns the refusal.
    """
    # Inside tmp_path, so the rendered table shows whole paths — it truncates cells at 48
    # characters, which pytest's long tmp dirs would otherwise eat.
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))  # prune reads ~/.herdr/worktrees
    reports = Path("reports")
    reports.mkdir()
    old = _plant_report(reports, "a-20260101T000000Z.md", age_days=200)
    fresh = _plant_report(reports, "a-20260927T000000Z.md", age_days=1)
    base = [
        "--config",
        "jobs.yaml",
        "prune",
        "reports",
        "--reports-dir",
        "reports",
        "--older-than",
        "90",
    ]

    assert cli.main([*base, "--dry-run"]) == 0
    out = capsys.readouterr()
    assert "reports/a-20260101T000000Z.md" in out.out
    assert "reports/a-20260927T000000Z.md" in out.out
    assert "keep (fresh)" in out.out
    assert old.exists() and fresh.exists(), "--dry-run must not delete"

    assert cli.main(base) == 2
    out = capsys.readouterr()
    assert "refusing to delete without --yes" in out.err
    assert "a-20260101T000000Z.md" in out.out, (
        "the listing still prints, to decide with"
    )
    assert old.exists() and fresh.exists(), "no --yes means no deletion"

    # --yes is what deletes, and only the collectable entry.
    assert cli.main([*base, "--yes"]) == 0
    assert "removed 1" in capsys.readouterr().out
    assert not old.exists() and fresh.exists()

    # Both modes at once is a usage error, not a silent preference for one of them.
    with pytest.raises(SystemExit):
        cli.main([*base, "--dry-run", "--yes"])

    # A negative window is rejected rather than silently collecting everything.
    assert cli.main([*base, "--older-than", "-1", "--dry-run"]) == 1
    assert "non-negative" in capsys.readouterr().err
    assert fresh.exists()


def test_prune_reports_takes_its_window_from_config(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """With no `--older-than`, the window comes from `retention.reports_max_age_days` — so one
    setting governs both `prune reports` and the fallback, instead of a second flag that can
    disagree with it. A config that cannot be parsed falls back to the documented 90 days
    rather than refusing to run: a destructive command should not be unusable because an
    unrelated file is broken."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))  # prune reads ~/.herdr/worktrees
    reports = Path("reports")
    reports.mkdir()
    # 40 days old: past the configured 30-day window, inside the 90-day fallback. One file
    # distinguishes the two.
    forty_days = _plant_report(reports, "a-20260819T000000Z.md", age_days=40)
    config_path = Path("jobs.yaml")
    config_path.write_text(
        "version: 1\nretention:\n  reports_max_age_days: 30\njobs: []\n"
    )
    base = [
        "--config",
        "jobs.yaml",
        "prune",
        "reports",
        "--reports-dir",
        "reports",
        "--dry-run",
    ]

    assert cli.main(base) == 0
    assert "would remove 1" in capsys.readouterr().out
    assert forty_days.exists()

    # A broken config still prunes, on the built-in window — 40 days is inside 90.
    config_path.write_text("version: 1\njobs: [\n")
    assert cli.main(base) == 0
    assert "would remove 0" in capsys.readouterr().out

    # An explicit --older-than overrides both.
    assert cli.main([*base, "--older-than", "5"]) == 0
    assert "would remove 1" in capsys.readouterr().out


def test_prune_history_uses_its_own_window_and_spares_the_live_file(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """`prune history` collects old *rolls* and never the live file, at any window. The
    built-in 365-day window is deliberately generous — this is a by-name command, and the
    earliest roll holds a long-lived job's first record (see
    `reports_prune.prune_rolled_history`)."""
    monkeypatch.chdir(tmp_path)
    history_path = Path("history.jsonl")
    history_path.write_text("")
    old_roll = rolled_path(history_path, datetime(2024, 1, 1, tzinfo=UTC))
    old_roll.write_text('{"ts": "2024-01-01T00:00:00Z", "job": "a", "state": "done"}\n')
    recent_roll = rolled_path(history_path, datetime(2026, 9, 27, tzinfo=UTC))
    recent_roll.write_text(
        '{"ts": "2026-09-27T00:00:00Z", "job": "a", "state": "done"}\n'
    )
    for path, age_days in ((old_roll, 400), (recent_roll, 1)):
        stamp = time.time() - age_days * 86_400
        os.utime(path, (stamp, stamp))
    os.utime(history_path, (0, 0))  # ancient, and still not a candidate
    monkeypatch.setattr(cli, "default_history_path", lambda: history_path)

    assert cli.main(["prune", "history", "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "would remove 1" in out, "400 days is past the 365-day built-in window"
    assert "history-2024" in out
    assert old_roll.exists() and recent_roll.exists() and history_path.exists()

    # --older-than 0 collects the recent roll too; the live file is still not a candidate,
    # which the count (2 of the 2 rolls) is the assertion for.
    assert cli.main(["prune", "history", "--dry-run", "--older-than", "0"]) == 0
    assert "would remove 2" in capsys.readouterr().out
    assert history_path.exists()

    # And with --yes, only the rolls go.
    assert cli.main(["prune", "history", "--yes", "--older-than", "0"]) == 0
    assert "removed 2" in capsys.readouterr().out
    assert not old_roll.exists() and not recent_roll.exists()
    assert history_path.exists() and history_path.read_text() == ""


def test_pipeline_run_reads_trusted_review_authors_from_config(tmp_path: Path) -> None:
    jobs_dir = tmp_path / "jobs.d"
    jobs_dir.mkdir()
    (jobs_dir / "trusted_review_authors.yaml").write_text("- alice\n")
    args = argparse.Namespace(config=jobs_dir)
    assert cli._configured_trusted_review_authors(args) == ("alice",)


def test_pipeline_run_trusts_only_the_gh_user_when_config_is_unreadable(
    tmp_path: Path,
) -> None:
    """A broken or missing config must not stop `pipeline-run` from writing its report;
    it falls back to the narrowest set (no configured logins, so only the gh user)."""
    args = argparse.Namespace(config=tmp_path / "missing.d")
    assert cli._configured_trusted_review_authors(args) == ()


# -- tick lock: `tick` defers, manual `run` refuses, while another holder has it ---------


class _NotifyingClient:
    """The one HerdrClient call a manual run makes itself: the terminal notification."""

    def notification_show(self, title, *, body=None, sound="none"):
        pass


class _NoLiveAgentsClient(_NotifyingClient):
    """`_NotifyingClient` plus the live-agent query a dispatch makes: no agent is live."""

    def agent_statuses(self) -> dict[str, str]:
        return {}


def _prepare_run_cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Config with one plain job `a` and the lock path under tmp_path; returns the lock path."""
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    config_path = _write_worktree_job_config(tmp_path, repo)
    lock_path = tmp_path / "tick.lock"
    monkeypatch.setattr(cli, "default_config_path", lambda: config_path)
    monkeypatch.setattr(cli, "default_lock_path", lambda: lock_path)
    return lock_path


def test_cmd_tick_runs_without_taking_the_global_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Issue 079: `tick.lock` covers only brief decision phases, not the whole tick, so a
    holder elsewhere (a long run used to hold it) no longer makes the tick exit unseen.
    The decision phases themselves skip when they cannot get it."""
    lock_path = _prepare_run_cli(tmp_path, monkeypatch)
    calls: list[str] = []

    def fake_run_tick(*a, **kw):
        calls.append("run_tick")
        return TickOutcome(summaries=(), any_job_failed=False)

    monkeypatch.setattr(cli, "run_tick", fake_run_tick)
    with cli.tick_lock(lock_path) as holder_acquired:
        assert holder_acquired
        assert cli.main(["tick"]) == 0
    assert calls == ["run_tick"]


def test_cmd_run_refuses_while_the_job_lock_is_held(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A manual run of a job shares its `rt-<job>` agent name and checkout with a scheduled
    dispatch, so it refuses while *that job's* dispatch lock is held (issue 079). The global
    tick lock is no longer the thing a run contends for."""
    _prepare_run_cli(tmp_path, monkeypatch)

    def fail_execute_run(*a, **kw):
        raise AssertionError("execute_run must not run while the job lock is held")

    patch_dispatch(monkeypatch, "execute_run", fail_execute_run)
    history = tmp_path / "state" / "history.jsonl"
    with tick.job_lock(history, "a") as holder_acquired:
        assert holder_acquired
        assert cli.main(["run", "a"]) == 1


def test_cmd_run_holds_the_job_lock_while_the_job_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lock_path = _prepare_run_cli(tmp_path, monkeypatch)
    history = tmp_path / "state" / "history.jsonl"
    job_lock_free_during_run: list[bool] = []
    tick_lock_free_during_run: list[bool] = []

    def fake_execute_run(job, client, *, run_id, **_):
        with tick.job_lock(history, job.name) as acquired:
            job_lock_free_during_run.append(acquired)
        with cli.tick_lock(lock_path) as acquired:
            tick_lock_free_during_run.append(acquired)
        return RunOutcome(state="done", run_id=run_id)

    patch_dispatch(monkeypatch, "execute_run", fake_execute_run)
    patch_dispatch(monkeypatch, "_live_agent_exists", lambda client, job: False)
    monkeypatch.setattr(cli, "HerdrClient", lambda: _NotifyingClient())

    assert cli.main(["run", "a"]) == 0
    assert job_lock_free_during_run == [False]
    assert tick_lock_free_during_run == [True]
    with tick.job_lock(history, "a") as acquired:
        assert acquired, "the job lock must be released once the run finishes"
    with cli.tick_lock(lock_path) as acquired:
        assert acquired, "the run never held the global lock"


def test_cmd_run_dry_run_ignores_the_tick_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lock_path = _prepare_run_cli(tmp_path, monkeypatch)
    with cli.tick_lock(lock_path) as holder_acquired:
        assert holder_acquired
        assert cli.main(["run", "a", "--dry-run"]) == 0


# ---------------------------------------------------------------------------
# Issue 066: inspect-only `review-scan` subcommand (spec 20261021T050000Z)
# ---------------------------------------------------------------------------

_SCAN_DISPOSITIONS = frozenset(
    {
        "would_dispatch",
        "author_mismatch",
        "routine_owned_branch",
        "fork_pr",
        "max_attempts_exceeded",
        "review_already_posted",
        "quota_wait",
        "over_cap",
    }
)

_TS = datetime(2026, 10, 20, 12, 0, 0, tzinfo=UTC)


def _code(call: Callable[[], object]) -> int:
    """`cli.main` for handler returns; SystemExit (argparse usage/exit) unwrapped.

    The observable exit code either way, so the tests pin the contract rather than
    whether the handler returns 2 or argparse raises SystemExit(2)."""
    try:
        code = call()
    except SystemExit as e:
        code = e.code
    if code is None:
        return 0
    if isinstance(code, int):
        return code
    return 2  # a string code means argparse's usage exit


def _write_review_scan_config(tmp_path: Path) -> Path:
    """One `kind: review` job to scan plus a non-review job for the wrong-kind exit."""
    path = tmp_path / "jobs.yaml"
    path.write_text(
        "version: 1\n"
        "jobs:\n"
        "  - name: review-my-prs\n"
        "    cron: '30 8 * * *'\n"
        "    kind: review\n"
        "    select: [author]\n"
        "    max_workers_per_tick: 1\n"
        f"  - name: not-review\n"
        "    cron: '0 3 * * *'\n"
        f"    repo: {tmp_path / 'plain-repo'}\n"
    )
    return path


def _review_scan_setup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, gh: FakeGitHub
) -> Path:
    """Point the global `--config` at the tmp jobs file, the state dir at
    `tmp/state` (history, reports, repos all resolve from the env var), and the
    handler's RealGhClient at the fake."""
    config_path = _write_review_scan_config(tmp_path)
    monkeypatch.setenv("HERDR_PLUGIN_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(cli, "RealGhClient", lambda: gh)
    return config_path


def _scan_argv(config_path: Path, *extra: str) -> list[str]:
    """Argv for `review-scan` over the default review job. A leading non-flag extra
    replaces that job name (how a test targets another job); anything else is flags,
    appended after the job."""
    job = "review-my-prs"
    rest = list(extra)
    if rest and not rest[0].startswith("-"):
        job = rest.pop(0)
    return ["--config", str(config_path), "review-scan", job, *rest]


def _mixed_review_gh() -> FakeGitHub:
    """Six PRs in one repo hitting every pre-dispatch disposition: #1 author_mismatch
    and #2 routine_owned_branch (scan skips), #3 max_attempts_exceeded (budget, seeded
    in history), #4 review_already_posted (trusted marker), #5 would_dispatch, and #6
    over_cap under the 1-worker cap. Sorted by target_key, the numbering is the order."""
    prs = (
        _pr(1, repo="acme/alpha", author="someone-else"),
        _pr(2, repo="acme/alpha", head_ref="auto/nightly"),
        _pr(3, repo="acme/alpha"),
        _pr(4, repo="acme/alpha"),
        _pr(5, repo="acme/alpha", created_at="2026-10-01T00:00:00Z"),
        _pr(6, repo="acme/alpha", created_at="2026-10-02T00:00:00Z"),
    )
    gh = ReviewGh(prs=prs)
    _already_posted(gh, "acme/alpha#4")
    return gh


_MIXED_DISPOSITIONS = {
    1: "author_mismatch",
    2: "routine_owned_branch",
    3: "max_attempts_exceeded",
    4: "review_already_posted",
    5: "would_dispatch",
    6: "over_cap",
}


def _seed_mixed_history(tmp_path: Path) -> None:
    """A spent attempt for `acme/alpha#3` so the budget stage skips it."""
    history = tmp_path / "state" / "history.jsonl"
    history.parent.mkdir(parents=True, exist_ok=True)
    append(
        history,
        HistoryRecord(
            ts=_TS,
            job="review-my-prs",
            state="done",
            run_id="prior",
            extra={"target_key": "acme/alpha#3"},
        ),
    )


def test_review_scan_cli_wiring() -> None:
    """`review-scan` is wired like `refine-issue`/`ps`/`scheduled`: `sub.add_parser`
    with `set_defaults(handler=_cmd_review_scan)`, a required positional `job`,
    `--limit` (default 100) and a `--json` flag — under the global `--config`, with no
    per-command `--config`."""
    parser = cli._build_parser()
    subparsers_action = next(
        action
        for action in parser._actions
        if isinstance(action, argparse._SubParsersAction)
    )
    assert "review-scan" in subparsers_action.choices
    sub = subparsers_action.choices["review-scan"]

    args = parser.parse_args(["review-scan", "review-my-prs"])
    assert args.handler is cli._cmd_review_scan
    assert args.job == "review-my-prs"
    assert args.limit == 100
    assert args.json is False

    opted = parser.parse_args(["review-scan", "j", "--limit", "7", "--json"])
    assert opted.limit == 7
    assert opted.json is True

    # The config flag is the parser-level one; the subcommand adds its own nothing.
    assert not any("--config" in a.option_strings for a in sub._actions)
    assert parser.parse_args(["--config", "jobs.d", "review-scan", "j"]).config == Path(
        "jobs.d"
    )
    # `job` is required, like `run`/`history`.
    with pytest.raises(SystemExit):
        parser.parse_args(["review-scan"])


def test_review_scan_missing_job_and_non_review_kind_exit_codes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A missing job exits EXIT_FAILURE (1) with the problem named on stderr; a resolved
    job whose `kind` is not `review` is a usage error, EXIT_USAGE (2), also named."""
    config_path = _review_scan_setup(tmp_path, monkeypatch, gh=ReviewGh())

    assert _code(lambda: cli.main(_scan_argv(config_path, "no-such-job"))) == 1
    err = capsys.readouterr().err
    assert "no-such-job" in err

    assert _code(lambda: cli.main(_scan_argv(config_path, "not-review"))) == 2
    err = capsys.readouterr().err
    assert "not-review" in err
    assert "kind" in err.lower()

    # And a review job resolves: the same invocation goes on to a successful scan.
    assert _code(lambda: cli.main(_scan_argv(config_path))) == 0


def test_review_scan_auth_and_search_failures_exits_1_stderr(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """No silent empty output: an `api_user()` failure and a failed search each exit 1
    with the reason on stderr — never a clean empty list."""
    config_path = _write_review_scan_config(tmp_path)
    monkeypatch.setenv("HERDR_PLUGIN_STATE_DIR", str(tmp_path / "state"))

    def not_logged_in() -> str:
        raise GitHubError("gh: not logged in")

    gh = ReviewGh()
    gh.on["api_user"] = not_logged_in
    monkeypatch.setattr(cli, "RealGhClient", lambda: gh)
    assert _code(lambda: cli.main(_scan_argv(config_path))) == 1
    captured = capsys.readouterr()
    assert "gh_auth_missing" in captured.err
    assert captured.out.strip() == ""

    monkeypatch.setattr(cli, "RealGhClient", lambda: ReviewGh(search_fail=True))
    assert _code(lambda: cli.main(_scan_argv(config_path))) == 1
    captured = capsys.readouterr()
    assert "search_failed" in captured.err
    assert captured.out.strip() == ""

    # `--json` carries the same failure contract: errors to stderr, no JSON on stdout.
    monkeypatch.setattr(cli, "RealGhClient", lambda: ReviewGh(search_fail=True))
    assert _code(lambda: cli.main(_scan_argv(config_path, "--json"))) == 1
    captured = capsys.readouterr()
    assert "search_failed" in captured.err
    assert captured.out.strip() == ""


def test_review_scan_human_output_sorted_dispositions_and_note(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Header (job, select modes, gh login, enumerated; no truncated field on a clean
    search) + the eligibility-only note, then one line per PR sorted by target_key
    carrying target_key, select_mode and exactly one disposition from the closed set.
    Exit 0 on a successful scan regardless of outcome count."""
    config_path = _review_scan_setup(tmp_path, monkeypatch, gh=_mixed_review_gh())
    _seed_mixed_history(tmp_path)

    assert _code(lambda: cli.main(_scan_argv(config_path))) == 0
    out = capsys.readouterr().out

    # Header: job name, select modes, gh login, enumerated count, and no truncated
    # field for an untruncated search.
    assert "review-my-prs" in out
    assert "author" in out
    assert re.search(r"\bme\b", out)  # the gh login
    assert re.search(r"enumerat", out) and "6" in out
    assert "truncat" not in out.lower()

    # One line per PR, sorted by target_key, exactly one disposition each.
    lines = [line for line in out.splitlines() if "acme/alpha#" in line]
    assert len(lines) == 6
    keys = re.findall(r"acme/alpha#\d+", "\n".join(lines))
    assert keys == sorted(keys)
    assert len(set(keys)) == 6
    for number, disposition in _MIXED_DISPOSITIONS.items():
        (line,) = (line for line in lines if f"acme/alpha#{number}" in line)
        assert "author" in line, "select_mode must be on the line"
        assert "skipped" not in line, "no generic 'skipped' disposition"
        hits = {
            known
            for known in _SCAN_DISPOSITIONS
            if re.search(rf"(?<![\w-]){known}(?![\w-])", line)
        }
        assert hits == {disposition}

    # The eligibility-only note: "would dispatch" is not "next tick will run it".
    assert "would dispatch" in out
    assert re.search(r"schedule|cron|next tick", out)

    # Exit 0 with nothing to review at all, too.
    monkeypatch.setattr(cli, "RealGhClient", lambda: ReviewGh())
    assert _code(lambda: cli.main(_scan_argv(config_path))) == 0


def test_review_scan_json_stdout_only_array_with_pinned_fields(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Under `--json`, stdout parses as one JSON array of objects with exactly the
    pinned fields (`number` an int), sorted by target_key; header and note go to
    stderr; exit codes match the human path's."""
    config_path = _review_scan_setup(tmp_path, monkeypatch, gh=_mixed_review_gh())
    _seed_mixed_history(tmp_path)

    assert _code(lambda: cli.main(_scan_argv(config_path, "--json"))) == 0
    captured = capsys.readouterr()
    data = json.loads(captured.out)  # any non-JSON text on stdout breaks this
    assert isinstance(data, list)
    assert len(data) == 6
    pinned = {
        "target_key",
        "repo",
        "number",
        "title",
        "url",
        "select_mode",
        "disposition",
    }
    assert all(set(obj) == pinned for obj in data)
    assert all(isinstance(obj["number"], int) for obj in data)
    keys = [obj["target_key"] for obj in data]
    assert keys == sorted(keys)
    for obj in data:
        number = int(obj["target_key"].partition("#")[2])
        assert obj["repo"] == "acme/alpha"
        assert obj["title"] == f"PR {number}"
        assert obj["url"] == f"https://example.invalid/acme/alpha/{number}"
        assert obj["select_mode"] == "author"
        assert obj["disposition"] == _MIXED_DISPOSITIONS[number]

    # Header + note on stderr, not mixed into the document.
    assert "review-my-prs" in captured.err

    # Exit codes identical to the human path: an auth failure is still 1, with the
    # reason on stderr and no clean empty array on stdout.
    def not_logged_in() -> str:
        raise GitHubError("gh: not logged in")

    gh = ReviewGh()
    gh.on["api_user"] = not_logged_in
    monkeypatch.setattr(cli, "RealGhClient", lambda: gh)
    assert _code(lambda: cli.main(_scan_argv(config_path, "--json"))) == 1
    captured = capsys.readouterr()
    assert "gh_auth_missing" in captured.err
    assert captured.out.strip() == ""


def test_review_scan_is_read_only_touches_nothing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Read-only by observation, not by hoping a happy path writes nothing: history
    bytes and mtime unchanged, no `reports/review-*.md`, no repos/worktree dir, and no
    herdr/agent/notification call at all."""
    config_path = _review_scan_setup(
        tmp_path, monkeypatch, gh=ReviewGh(prs=(_pr(1, repo="acme/alpha"),))
    )
    state = tmp_path / "state"
    history = state / "history.jsonl"
    history.parent.mkdir(parents=True, exist_ok=True)
    append(
        history,
        HistoryRecord(ts=_TS, job="review-my-prs", state="registered"),
    )
    before = (history.read_bytes(), history.stat().st_mtime_ns)

    def _no_herdr(*_a: object, **_k: object) -> None:
        raise AssertionError("review-scan must not touch herdr/agents/notifications")

    def _no_execute(*_a: object, **_k: object) -> None:
        raise AssertionError("review-scan must not run agents")

    monkeypatch.setattr(cli, "HerdrClient", _no_herdr)
    patch_dispatch(monkeypatch, "execute_run", _no_execute)

    assert _code(lambda: cli.main(_scan_argv(config_path))) == 0
    captured = capsys.readouterr()
    assert captured.out.strip(), "a successful scan still prints its human output"
    assert (history.read_bytes(), history.stat().st_mtime_ns) == before
    assert (
        not (state / "reports").exists()
        or list((state / "reports").glob("review-*.md")) == []
    )
    assert not (state / "repos").exists(), "no clone, so no worktree either"


def test_review_scan_limit_validation_and_forwarding(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """`--limit` outside 1–100 is a usage error (2) — before any search call — and an
    in-range `--limit` is forwarded verbatim; the default is 100."""
    gh = ReviewGh(prs=(_pr(1, repo="acme/alpha"),))
    config_path = _review_scan_setup(tmp_path, monkeypatch, gh=gh)
    argv = _scan_argv(config_path)

    def run(limit: str) -> int:
        return _code(lambda: cli.main([*argv, "--limit", limit]))

    for bad in ("0", "101", "-5"):
        assert run(bad) == 2
        assert "limit" in capsys.readouterr().err.lower()
    assert gh.search_calls == [], "the search must not run for an invalid limit"

    for good in ("1", "7", "100"):
        assert run(good) == 0
    assert [limit for _modes, limit in gh.search_calls] == [1, 7, 100]

    gh.search_calls.clear()
    assert _code(lambda: cli.main(argv)) == 0  # no --limit: the 100 default
    assert gh.search_calls[0][1] == 100


def test_review_scan_truncated_modes_note(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A truncated search is surfaced on the human path (header field / note naming the
    truncated mode), and the JSON path mirrors it on stderr without leaking non-JSON
    text onto stdout."""
    gh = ReviewGh(
        prs=(_pr(1, repo="acme/alpha"),),
        truncated_modes=("author",),
    )
    config_path = _review_scan_setup(tmp_path, monkeypatch, gh=gh)

    assert _code(lambda: cli.main(_scan_argv(config_path))) == 0
    out = capsys.readouterr().out
    truncated_lines = [line for line in out.splitlines() if "truncat" in line.lower()]
    assert truncated_lines, "the truncated search must be surfaced"
    assert any("author" in line for line in truncated_lines)
    assert re.search(r"acme/alpha#1", out), "the PR line is still there"

    assert _code(lambda: cli.main(_scan_argv(config_path, "--json"))) == 0
    captured = capsys.readouterr()
    data = json.loads(captured.out)  # stdout stays pure JSON
    assert isinstance(data, list) and len(data) == 1
    assert "truncat" in captured.err.lower(), "the JSON path mirrors the note on stderr"
    assert "author" in captured.err


# -- status agrees with the tick (issue 108) ---------------------------------------------


def _status_line(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    *,
    job_yaml: str,
    started_ago: timedelta,
    running: bool = False,
) -> str:
    """`status` output for one job registered before an occurrence `started_ago`, with a
    run in flight from that occurrence when `running`. `job_yaml` holds `{cron}`, filled
    with the daily cron that fired then."""
    occurrence = (datetime.now(UTC) - started_ago).replace(second=0, microsecond=0)
    config_path = tmp_path / "jobs.yaml"
    config_path.write_text(
        "version: 1\njobs:\n"
        + job_yaml.replace("{cron}", f"{occurrence.minute} {occurrence.hour} * * *")
    )
    history_path = tmp_path / "state" / "history.jsonl"
    registered = occurrence - timedelta(hours=1)
    append(history_path, HistoryRecord(ts=registered, job="job", state="registered"))
    if running:
        append(
            history_path,
            HistoryRecord(ts=occurrence, job="job", state="running", run_id="job-1"),
        )

    assert cli.main(["--config", str(config_path), "status"]) == 0

    return capsys.readouterr().out.strip()


def test_status_shows_no_schedule_for_an_event_job(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    line = _status_line(
        tmp_path,
        capsys,
        job_yaml=event_job_yaml("job", "{cron}", tmp_path),
        started_ago=timedelta(minutes=5),
    )

    assert line == "job: last=never run; no schedule"


def test_status_shows_a_pipeline_in_flight_as_running(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    line = _status_line(
        tmp_path,
        capsys,
        job_yaml=(
            "  - name: job\n"
            "    kind: pipeline\n"
            "    cron: '{cron}'\n"
            f"    repo: {tmp_path}\n"
            "    prompt_file: docs/pipeline/orchestrator-prompt.md\n"
            "    deadline_ms: 25200000\n"
        ),
        started_ago=timedelta(hours=5),
        running=True,
    )

    assert line == "job: last=never run; running"


def test_status_keeps_due_now_for_a_routine_with_an_event_trigger(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    line = _status_line(
        tmp_path,
        capsys,
        job_yaml=(
            "  - name: job\n"
            f"    repo: {tmp_path}\n"
            "    trigger:\n"
            "      cron: '{cron}'\n"
            "      event:\n"
            "        github_event:\n"
            "          query: prs:labels\n"
            "          repo: owner/repo\n"
            "          match: {label: ship-it}\n"
        ),
        started_ago=timedelta(minutes=5),
    )

    assert line == "job: last=never run; due now"


@pytest.mark.parametrize(
    ("started_ago", "running", "expected"),
    [
        pytest.param(timedelta(minutes=5), False, "not due", id="within-catch-up"),
        pytest.param(timedelta(hours=5), False, "not due", id="past-catch-up"),
        pytest.param(timedelta(minutes=5), True, "running", id="with-an-open-run"),
    ],
)
def test_status_owes_a_disabled_job_no_run(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    started_ago: timedelta,
    running: bool,
    expected: str,
) -> None:
    line = _status_line(
        tmp_path,
        capsys,
        job_yaml=(
            "  - name: job\n"
            f"    repo: {tmp_path}\n"
            "    prompt: hello\n"
            "    enabled: false\n"
            "    cron: '{cron}'\n"
        ),
        started_ago=started_ago,
        running=running,
    )

    assert line == f"job [disabled]: last=never run; {expected}"


# -- a review target in its once-a-day quota wait (issue 117) -----------------------------


def test_review_scan_shows_a_target_that_waits_a_day_after_eight_quota_walls(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    prs = (_pr(1, repo="acme/alpha"), _pr(2, repo="acme/alpha"))
    config_path = _review_scan_setup(tmp_path, monkeypatch, gh=ReviewGh(prs=prs))
    history = tmp_path / "state" / "history.jsonl"
    history.parent.mkdir(parents=True, exist_ok=True)
    for hours_ago in range(8, 0, -1):
        append(
            history,
            HistoryRecord(
                ts=datetime.now(UTC) - timedelta(hours=hours_ago),
                job="review-my-prs",
                state="failed",
                run_id=f"walled-{hours_ago}",
                extra={"target_key": "acme/alpha#1", "reason": "quota_exhausted"},
            ),
        )

    assert _code(lambda: cli.main(_scan_argv(config_path))) == 0

    out = capsys.readouterr().out
    assert "acme/alpha#1  select_mode=author  disposition=quota_wait" in out
    assert "acme/alpha#2  select_mode=author  disposition=would_dispatch" in out


# -- a cron that never fires (issue 135) --------------------------------------------------

NEVER = "0 0 30 2 *"


class _RecordingClient(_NoLiveAgentsClient):
    def __init__(self) -> None:
        self.notifications: list[tuple[str, str | None]] = []

    def notification_show(self, title, *, body=None, sound="none"):
        self.notifications.append((title, body))


def _cron_jobs_d(tmp_path: Path, jobs: dict[str, str]) -> Path:
    """A jobs.d/ with one valid routine per name, given the YAML that holds its cron."""
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    files = {
        f"{name}.yaml": (
            f"name: {name}\n"
            f"repo: {repo}\n"
            "timezone: UTC\n"
            "prompt: Write findings to $ROUTINE_REPORT.\n"
            f"{schedule}\n"
        )
        for name, schedule in jobs.items()
    }
    # A real tick would clean the real /tmp.
    files["defaults.yaml"] = "tmp_hygiene: {enabled: false}\n"
    return _make_jobs_d(tmp_path, files)


def _tick_at(
    now: datetime, config_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[int, _RecordingClient]:
    """The exit code of `tick` at `now`, and the client that got its notifications. Every
    agent run ends as done."""

    class _Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now

    client = _RecordingClient()
    monkeypatch.setattr(cli, "datetime", _Clock)
    monkeypatch.setattr(cli, "HerdrClient", lambda: client)
    patch_dispatch(monkeypatch, "ensure_repo", lambda job: job.repo)
    patch_dispatch(
        monkeypatch,
        "execute_run",
        lambda job, client, *, run_id, **_: RunOutcome(state="done", run_id=run_id),
    )
    return cli.main(["--config", str(config_path), "tick"]), client


@pytest.mark.parametrize(
    ("cron", "schedule"),
    [
        pytest.param(NEVER, f"cron: '{NEVER}'", id="cron"),
        pytest.param(NEVER, f"trigger: {{cron: '{NEVER}'}}", id="trigger-cron"),
        # The first Monday of a month is never its 15th.
        pytest.param("0 0 15 * 1#1", "cron: '0 0 15 * 1#1'", id="day-and-nth-weekday"),
        pytest.param(NEVER, f"cron: '{NEVER}'\nenabled: false", id="disabled"),
        pytest.param(
            NEVER,
            f"cron: '{NEVER}'\n"
            "kind: gated\n"
            "checks:\n"
            "  - github_event:\n"
            "      query: prs:labels\n"
            "      repo: owner/repo\n"
            "      match: {label: ready-for-agent}",
            id="gated-event-job",
        ),
    ],
)
def test_validate_reports_a_cron_that_never_fires(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], cron: str, schedule: str
) -> None:
    jobs_dir = _cron_jobs_d(tmp_path, {"good": "cron: '0 3 * * *'", "never": schedule})

    assert cli.main(_validate_argv(jobs_dir, tmp_path)) == 1

    err = capsys.readouterr().err
    about_the_cron = [line for line in err.splitlines() if cron in line]
    assert about_the_cron == [
        f"error: never: cron '{cron}' never fires: no date matches it"
    ]
    assert "good" not in err


@pytest.mark.parametrize("cron", [NEVER, "0 0 1 1 * 0 2020"])
def test_status_and_scheduled_list_every_job_next_to_a_cron_with_no_date_left(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], cron: str
) -> None:
    config = str(
        _cron_jobs_d(
            tmp_path, {"good": "cron: '0 3 * * *'", "never": f"cron: '{cron}'"}
        )
    )

    assert cli.main(["--config", config, "status"]) == 0
    assert capsys.readouterr().out.splitlines() == [
        "good: last=never run; not due",
        "never: last=never run; not due",
    ]

    assert cli.main(["--config", config, "scheduled"]) == 0
    good, never = capsys.readouterr().out.splitlines()[-2:]
    assert "0 3 * * *" in good
    assert "never (within 1y)" not in good
    assert cron in never
    assert "never (within 1y)" in never

    assert cli.main(["--config", config, "scheduled", "--json"]) == 0
    fires = {
        row["name"]: row["next_fire"] for row in json.loads(capsys.readouterr().out)
    }
    assert fires.keys() == {"good", "never"}
    assert fires["good"] is not None
    assert fires["never"] is None


def test_tick_runs_the_other_jobs_next_to_a_cron_that_never_fires(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = datetime(2026, 10, 20, 3, 1, tzinfo=UTC)
    config = _cron_jobs_d(
        tmp_path, {"good": "cron: '0 3 * * *'", "never": f"cron: '{NEVER}'"}
    )
    history = tmp_path / "state" / "history.jsonl"
    for job in ("good", "never"):
        append(
            history,
            HistoryRecord(ts=now - timedelta(hours=1), job=job, state="registered"),
        )

    code, client = _tick_at(now, config, monkeypatch)

    assert [r.state for r in read_job(history, "good")] == [
        "registered",
        "running",
        "done",
    ]
    assert [r.state for r in read_job(history, "never")] == ["registered"]
    assert [n for n in client.notifications if "never" in f"{n[0]} {n[1]}"] == []
    assert code == 0


def test_tick_runs_a_cron_on_its_last_date(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The tick looks one occurrence past the one that is due, and here there is none."""
    now = datetime(2027, 1, 1, 0, 1, tzinfo=UTC)
    config = _cron_jobs_d(tmp_path, {"last": "cron: '0 0 1 1 * 0 2027'"})
    history = tmp_path / "state" / "history.jsonl"
    append(
        history,
        HistoryRecord(ts=now - timedelta(days=1), job="last", state="registered"),
    )

    code, _ = _tick_at(now, config, monkeypatch)

    assert [r.state for r in read_job(history, "last")] == [
        "registered",
        "running",
        "done",
    ]
    assert code == 0


@pytest.mark.parametrize(
    "cron",
    [
        pytest.param("0 0 1 1 * 0 1970", id="the-first-date-a-year-can-name"),
        pytest.param("0 0 1 1 * 0 2020", id="its-year-has-passed"),
        pytest.param("0 0 29 2 *", id="leap-day"),
        pytest.param("0 0 29 2 1#5", id="leap-day-on-a-monday"),
        # croniter reads two day fields as "or": this one fires on Mondays in February.
        pytest.param("0 0 30 2 1", id="no-such-date-or-a-monday"),
        pytest.param("0 0 1 1 * 0 2090", id="further-than-croniter-looks"),
    ],
)
def test_a_cron_that_fires_in_some_year_is_accepted(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], cron: str
) -> None:
    """No date is asserted: whether the next one is within a year depends on today."""
    config = _cron_jobs_d(tmp_path, {"rare": f"cron: '{cron}'"})

    assert cli.main(_validate_argv(config, tmp_path)) == 0
    assert "ok: 1 job(s) valid" in capsys.readouterr().out
    assert cli.main(["--config", str(config), "status"]) == 0
    assert capsys.readouterr().out == "rare: last=never run; not due\n"
    assert cli.main(["--config", str(config), "scheduled"]) == 0
    assert cron in capsys.readouterr().out
