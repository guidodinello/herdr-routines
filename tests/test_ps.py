"""Tier-1/2 tests for `herdr-routines ps` (spec 20260825T070012Z): the running table must
handle zero live agents gracefully, cross-reference in-progress pipeline state.json runs into
stage indicators instead of bare names, and stay strictly read-only. Mirrors the fake-client /
fake-CommandRunner patterns of test_tick.py / test_herdr.py."""

import hashlib
import json
from pathlib import Path

import pytest

from herdr_routines import cli
from herdr_routines.herdr import HerdrCliError
from herdr_routines.runner import (
    default_reports_dir,
)

RUN_ID = "20260825T070012Z"


@pytest.fixture(autouse=True)
def _hermetic_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`ps` reads run state from `~/.herdr/worktrees`; never the developer's own."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))


class FakeRunner:
    """Records argvs and returns canned responses (same shape as test_herdr.py's)."""

    def __init__(self, responses: list[tuple[int, str, str]]) -> None:
        self._responses = list(responses)
        self.calls: list[list[str]] = []

    def __call__(
        self, argv: list[str], *, timeout_s: float | None
    ) -> tuple[int, str, str]:
        self.calls.append(argv)
        return self._responses.pop(0)


def ok(body: dict) -> tuple[int, str, str]:
    return 0, json.dumps(body), ""


class FakeStatusClient:
    def __init__(
        self, statuses: dict[str, str] | None = None, *, raise_error: bool = False
    ):
        self._statuses = statuses or {}
        self._raise_error = raise_error

    def agent_statuses(self) -> dict[str, str]:
        if self._raise_error:
            raise HerdrCliError("server unreachable", exit_code=1)
        return self._statuses


def setup_state_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point HERDR_PLUGIN_STATE_DIR (hence default_reports_dir/default_history_path) at tmp."""
    state_dir = tmp_path / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HERDR_PLUGIN_STATE_DIR", str(state_dir))
    return state_dir


def write_pipeline_state(
    *,
    run_id: str = RUN_ID,
    current_stage: int = 3,
    with_report: bool = False,
) -> Path:
    """What `pipeline-prepare` writes, where it writes it: the run's shared worktree."""
    worktree = (
        Path.home() / ".herdr" / "worktrees" / "herdr-routines"
    ) / f"auto-pipeline-{run_id}"
    worktree.mkdir(parents=True, exist_ok=True)
    state_path = worktree / "state.json"
    state_path.write_text(
        json.dumps(
            {
                "run_id": run_id,
                "current_stage": current_stage,
                "deadline_epoch": 1_756_130_412,
                "branch": f"auto/pipeline-{run_id}",
                "shared_workspace": "w1G",
            }
        )
    )
    if with_report:
        reports = default_reports_dir()
        reports.mkdir(parents=True, exist_ok=True)
        (reports / f"pipeline-{run_id}.md").write_text("# report\n")
    return state_path


def install_fake_client(monkeypatch: pytest.MonkeyPatch, client: object) -> None:
    monkeypatch.setattr(cli, "HerdrClient", lambda: client)


# --- criterion 1 ---------------------------------------------------------------------------


def test_status_running_table_handles_empty(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Zero live agents must print an empty table plus a warning and exit 0 — not crash."""
    setup_state_dir(tmp_path, monkeypatch)
    install_fake_client(monkeypatch, FakeStatusClient({}))

    assert cli.main(["ps"]) == 0

    captured = capsys.readouterr()
    assert "AGENT" in captured.out  # header-only table
    assert "pl-" not in captured.out and "rt-" not in captured.out
    assert "warning" in captured.err.lower()


def test_status_running_table_survives_unreachable_herdr(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Same graceful path when the Herdr server is down (HerdrCliError), per spec v2."""
    setup_state_dir(tmp_path, monkeypatch)
    install_fake_client(monkeypatch, FakeStatusClient(raise_error=True))

    assert cli.main(["ps"]) == 0

    captured = capsys.readouterr()
    assert "AGENT" in captured.out
    err_lines = [line for line in captured.err.splitlines() if line.strip()]
    # Exactly one warning: the "herdr unavailable" line must not be doubled by the
    # generic "nothing currently running" fallback (PR #41 review note).
    assert len(err_lines) == 1
    assert "unavailable" in err_lines[0]


# --- criterion 2 ---------------------------------------------------------------------------


def test_status_running_table_shows_pipeline_stage(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A working pl-<N>-<run_id> agent must be enriched to 'pipeline run … stage N/7'
    using the matching in-progress state.json under the reports dir — and settled agents
    (idle/done) must not be listed as running at all."""
    setup_state_dir(tmp_path, monkeypatch)
    write_pipeline_state(current_stage=3)  # the last stage that passed its gate
    install_fake_client(
        monkeypatch,
        FakeStatusClient({f"pl-4-{RUN_ID}": "working", "rt-a": "idle"}),
    )

    assert cli.main(["ps"]) == 0

    out = capsys.readouterr().out
    assert "stage 4/7" in out
    assert f"pipeline run {RUN_ID[:10]}" in out
    # idle agents stay registered until their pane closes but are not "running".
    assert "rt-a" not in out


@pytest.mark.parametrize(
    ("with_report", "detail"),
    [(False, f"pipeline run {RUN_ID[:10]}… stage 4/7"), (True, "")],
    ids=["in_progress", "finished"],
)
def test_ps_enriches_only_a_run_in_progress(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    with_report: bool,
    detail: str,
) -> None:
    setup_state_dir(tmp_path, monkeypatch)
    write_pipeline_state(with_report=with_report)
    junk = write_pipeline_state(run_id="20260101T000000Z")
    junk.write_text("{not json")  # skipped, not raised
    # Herdr lowercases agent names; matching must survive that (observed live).
    agent = f"pl-4-{RUN_ID.lower()}"
    install_fake_client(monkeypatch, FakeStatusClient({agent: "working"}))

    assert cli.main(["ps", "--json"]) == 0

    assert json.loads(capsys.readouterr().out) == [
        {"agent": agent, "status": "working", "detail": detail}
    ]


# --- criterion 5 (ps half; full both-commands version below) --------------------------------


def test_status_commands_are_read_only(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Neither `ps` nor `scheduled` may write jobs.yaml, history.jsonl, or any state.json
    (spec criterion 5). Snapshot content digests + mtimes around both commands."""
    state_dir = setup_state_dir(tmp_path, monkeypatch)
    state_file = write_pipeline_state(current_stage=2)
    history_file = state_dir / "history.jsonl"
    history_file.write_text(
        '{"ts": "2026-08-24T03:00:05Z", "job": "nightly", "state": "done"}\n'
    )
    repo = tmp_path / "repo"
    repo.mkdir(parents=True)
    config_path = tmp_path / "jobs.yaml"
    config_path.write_text(
        "version: 1\n"
        "jobs:\n"
        "  - name: nightly\n"
        "    cron: '0 3 * * *'\n"
        f"    repo: {repo}\n"
    )

    install_fake_client(monkeypatch, FakeStatusClient({}))

    def snapshot() -> dict[Path, tuple[str, int]]:
        out = {}
        for p in (config_path, history_file, state_file):
            data = p.read_bytes()
            out[p] = (
                hashlib.sha256(data).hexdigest(),
                p.stat().st_mtime_ns,
            )
        return out

    before = snapshot()
    try:
        assert cli.main(["ps"]) == 0
        # --config is a top-level option, so it precedes the subcommand.
        assert cli.main(["--config", str(config_path), "scheduled"]) == 0
    finally:
        capsys.readouterr()  # keep test output clean either way

    assert snapshot() == before


# --- table legibility (PR: visibility-table-legibility) --------------------------------------


def test_detail_column_dropped_when_no_row_has_one(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Only pl-<N>-<run_id> agents can be enriched, so on a host running routines but no
    pipeline the DETAIL column was always blank. Drop it rather than print dead width."""
    setup_state_dir(tmp_path, monkeypatch)
    install_fake_client(monkeypatch, FakeStatusClient({"rt-nightly": "working"}))

    assert cli.main(["ps"]) == 0

    out = capsys.readouterr().out
    assert "AGENT" in out and "STATUS" in out
    assert "DETAIL" not in out
    assert "rt-nightly" in out


def test_detail_column_kept_when_a_row_has_one(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A mixed table keeps DETAIL: the un-enrichable routine agent just leaves it blank."""
    setup_state_dir(tmp_path, monkeypatch)
    write_pipeline_state()
    install_fake_client(
        monkeypatch,
        FakeStatusClient({f"pl-4-{RUN_ID}": "working", "rt-nightly": "working"}),
    )

    assert cli.main(["ps"]) == 0

    out = capsys.readouterr().out
    assert "DETAIL" in out
    assert "stage 4/7" in out
    assert "rt-nightly" in out
