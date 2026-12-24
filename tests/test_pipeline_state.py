"""`pipeline_state`: the `state.json` of a pipeline run and the report that ends it
(issue 111), through its interface and with real files.

The tick, the watchdog and the nightly pipeline run from checkouts of different age, so
the keys, their types and the report's wording are a format on disk. The two documents
written out in full here are what an older reader expects to find.
"""

import json
import logging
import os
from datetime import UTC, datetime
from pathlib import Path

import pytest

from herdr_routines.pipeline_state import (
    RunState,
    agents_of_run,
    branch_in_flight,
    create_state,
    read_run,
    record_resume,
    report_outcome,
    runs_in_flight,
    state_path,
    write_report,
)

RUN_ID = "20261001T050000Z"
BRANCH = f"auto/pipeline-{RUN_ID}"
SESSION_1 = "ses_aaaaaaaaaaaaaaaaaaaaaaaaaaaa"
SESSION_2 = "ses_bbbbbbbbbbbbbbbbbbbbbbbbbbbb"
RESUMED_AT = datetime(2026, 10, 1, 12, 0, 0, tzinfo=UTC)

# What `pipeline-prepare` writes, key for key (synthetic values).
PREPARED: dict[str, object] = {
    "run_id": RUN_ID,
    "current_stage": 0,
    "pr_number": None,
    "shared_worktree": "/worktrees/auto-pipeline-20261001t050000z",
    "branch": BRANCH,
    "shared_workspace": "w1",
    "deadline_epoch": 1_790_000_000,
    "repo_parent": "/projects/herdr-routines",
    "resume_count": 0,
    "feature_source": "docs/process/issues/001-pick-a-feature.md",
    "artifact_paths": {
        "spec": "/worktrees/auto-pipeline-20261001t050000z/docs/pipeline/runs/"
        "20261001T050000Z/spec.md",
        "report": "/reports/pipeline-20261001T050000Z.md",
    },
    "stage_sessions": {},
}

# The same file after the stage loop has advanced it and the watchdog has resumed it.
ADVANCED: dict[str, object] = PREPARED | {
    "current_stage": 2,
    "pr_number": 42,
    "stage_sessions": {"1": SESSION_1, "2": SESSION_2},
    "stage_bases": {"3": "0123456789abcdef0123456789abcdef01234567"},
    "deadline_epoch": 1_790_100_000,
    "resume_count": 1,
    "resumed_at": "2026-10-01T12:00:00+00:00",
}


@pytest.fixture(autouse=True)
def _temporary_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))


def _as_written(document: dict[str, object]) -> str:
    return json.dumps(document, indent=2, sort_keys=True) + "\n"


def _typed(value: object) -> object:
    """`value` with every leaf's type beside it, so `1`, `1.0` and `True` differ."""
    if isinstance(value, dict):
        return {key: _typed(v) for key, v in value.items()}
    return (type(value), value)


def _assert_holds(path: Path, document: dict[str, object]) -> None:
    text = path.read_text()
    assert _typed(json.loads(text)) == _typed(document)
    assert text == _as_written(document)


def _write_state(
    root: Path, document: object, *, directory: str = f"auto-pipeline-{RUN_ID}"
) -> Path:
    path = root / directory / "state.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(document))
    return path


# -- the format on disk ----------------------------------------------------------------


def _create(worktree: Path) -> Path:
    return create_state(
        worktree,
        run_id=RUN_ID,
        branch=BRANCH,
        shared_workspace="w1",
        deadline_epoch=1_790_000_000,
        repo_parent=Path("/projects/herdr-routines"),
        issue_source="docs/process/issues/001-pick-a-feature.md",
        report=Path("/reports/pipeline-20261001T050000Z.md"),
    )


def test_a_new_run_is_written_with_every_key(tmp_path: Path) -> None:
    path = _create(tmp_path)

    assert path == tmp_path / "state.json"
    spec = tmp_path / "docs" / "pipeline" / "runs" / RUN_ID / "spec.md"
    _assert_holds(
        path,
        PREPARED
        | {
            "shared_worktree": str(tmp_path),
            "artifact_paths": {
                "spec": str(spec),
                "report": "/reports/pipeline-20261001T050000Z.md",
            },
        },
    )


def test_every_change_to_a_run_keeps_the_format(tmp_path: Path) -> None:
    path = tmp_path / "state.json"
    path.write_text(_as_written(PREPARED))

    state = RunState.read(path)
    state = state.record_base(3, "0123456789abcdef0123456789abcdef01234567")
    state = state.record_session(1, SESSION_1)
    state = state.record_session(2, SESSION_2)
    state = state.record_pr(42)
    state = state.pass_stage(2)
    record_resume(path, deadline_epoch=1_790_100_000, resume_count=1, at=RESUMED_AT)

    _assert_holds(path, ADVANCED)


def test_a_full_file_reads_back(tmp_path: Path) -> None:
    path = tmp_path / "state.json"
    path.write_text(_as_written(ADVANCED))

    run = read_run(path)
    state = RunState.read(path)

    assert run is not None
    assert (run.run_id, run.branch, run.issue_id) == (RUN_ID, BRANCH, "001")
    assert (run.deadline_epoch, run.passed_stage) == (1_790_100_000, 2)
    assert run.recorded_report == Path("/reports/pipeline-20261001T050000Z.md")
    assert run.repo_parent == Path("/projects/herdr-routines")
    assert (run.resume_count, run.sessions_issue) == (1, None)
    assert (state.run_id, state.branch, state.issue_id) == (RUN_ID, BRANCH, "001")
    assert (state.current_stage, state.pr_number) == (2, 42)
    assert state.session(2) == SESSION_2
    assert state.base(3) == "0123456789abcdef0123456789abcdef01234567"
    assert (state.session(3), state.base(4)) == (None, None)
    assert state.sessions_issue() is None


def test_keys_this_code_does_not_know_survive_a_change(tmp_path: Path) -> None:
    """A newer checkout may have written them."""
    path = tmp_path / "state.json"
    path.write_text(json.dumps(PREPARED | {"a_later_key": {"kept": True}}))

    RunState.read(path).pass_stage(1)
    record_resume(path, deadline_epoch=1, resume_count=1, at=RESUMED_AT)

    assert json.loads(path.read_text())["a_later_key"] == {"kept": True}


def test_record_resume_changes_three_keys_and_nothing_else(tmp_path: Path) -> None:
    """Even on an old file the stage loop could not read (no spec)."""
    path = tmp_path / "state.json"
    old: dict[str, object] = {"run_id": RUN_ID, "current_stage": 3}
    path.write_text(json.dumps(old))

    record_resume(path, deadline_epoch=5, resume_count=1, at=RESUMED_AT)

    assert json.loads(path.read_text()) == old | {
        "deadline_epoch": 5,
        "resume_count": 1,
        "resumed_at": "2026-10-01T12:00:00+00:00",
    }


def test_a_base_is_recorded_once(tmp_path: Path) -> None:
    path = tmp_path / "state.json"
    path.write_text(_as_written(PREPARED))
    state = RunState.read(path).record_base(3, "first")
    before = path.stat()

    again = state.record_base(3, "second")

    assert again.base(3) == "first"
    # Nothing was written: an atomic write would have put a new file there.
    assert path.stat().st_ino == before.st_ino
    assert json.loads(path.read_text())["stage_bases"] == {"3": "first"}


@pytest.mark.parametrize("missing", ["shared_worktree", "branch", "artifact_paths"])
def test_the_stage_loop_needs_the_spec_worktree_and_branch(
    tmp_path: Path, missing: str
) -> None:
    path = tmp_path / "state.json"
    path.write_text(json.dumps({k: v for k, v in PREPARED.items() if k != missing}))

    with pytest.raises(ValueError, match="pipeline-prepare"):
        RunState.read(path)


def test_a_failed_state_write_leaves_nothing_behind(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC 7 / G-9: the file only ever appears via `os.replace` of a tmpfile in the same
    directory, so a reader never sees a half-written one."""
    observed: list[tuple[Path, bool]] = []
    real_replace = os.replace

    def recording_replace(src: str, dst: str) -> None:
        observed.append((Path(src).parent, not Path(dst).exists()))
        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", recording_replace)
    _create(tmp_path / "first")
    assert observed == [(tmp_path / "first", True)]
    assert [p.name for p in (tmp_path / "first").iterdir()] == ["state.json"]

    def exploding_replace(src: str, dst: str) -> None:
        raise OSError("no space left on device")

    monkeypatch.setattr(os, "replace", exploding_replace)
    with pytest.raises(OSError):
        _create(tmp_path / "second")
    assert list((tmp_path / "second").iterdir()) == []


# -- the report ------------------------------------------------------------------------


def test_a_report_reads_back_and_keeps_its_wording(tmp_path: Path) -> None:
    report = tmp_path / "reports" / "pipeline-r.md"

    write_report(
        report,
        run_id="r",
        outcome="failed (quota_exhausted)",
        lines=["first", "second"],
        title="pipeline-run report",
    )

    assert report.read_text() == (
        "# Pipeline run r — pipeline-run report\n"
        "\n"
        "## Outcome: failed (quota_exhausted)\n"
        "\n"
        "first\n"
        "second\n"
    )
    assert report_outcome(report.read_text()) == "failed (quota_exhausted)"
    assert report_outcome("# Pipeline run r\n") is None


def test_a_failed_report_write_leaves_the_old_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Spec §8: a torn report would read as `interrupted_unknown`, and being non-empty it
    defeats the launcher's backstop."""
    report = tmp_path / "report.md"
    write_report(report, run_id="r", outcome="ok", lines=["first"], title="t")

    def boom(src: object, dst: object) -> None:
        raise OSError("disk gone")

    monkeypatch.setattr(os, "replace", boom)
    with pytest.raises(OSError, match="disk gone"):
        write_report(report, run_id="r", outcome="failed", lines=["second"], title="t")

    assert "## Outcome: ok" in report.read_text()
    assert [p.name for p in tmp_path.iterdir()] == ["report.md"]


# -- runs in flight --------------------------------------------------------------------


@pytest.mark.parametrize(
    "report_name", [f"pipeline-{RUN_ID}.md", f"{RUN_ID}.md", "recorded.md"]
)
def test_a_run_ends_with_a_report_at_any_of_three_paths(
    tmp_path: Path, report_name: str
) -> None:
    reports = tmp_path / "reports"
    reports.mkdir()
    _write_state(
        tmp_path,
        {
            "run_id": RUN_ID,
            "artifact_paths": {"report": str(reports / "recorded.md")},
        },
    )
    assert [r.run_id for r in runs_in_flight(tmp_path, reports)] == [RUN_ID]

    (reports / report_name).write_text("## Outcome: ok\n")

    assert runs_in_flight(tmp_path, reports) == []


def test_a_run_needs_an_id_but_no_deadline_to_be_in_flight(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    _write_state(tmp_path, {"run_id": "r1"}, directory="auto-pipeline-r1")
    _write_state(tmp_path, {"current_stage": 1}, directory="auto-pipeline-r2")

    runs = runs_in_flight(tmp_path, tmp_path / "reports")

    assert [(r.run_id, r.deadline_epoch, r.branch) for r in runs] == [
        ("r1", None, "auto/pipeline-r1")
    ]
    assert "missing run_id" in caplog.text


@pytest.mark.parametrize("content", [b"not json", b"[1, 2]", b'{"run_id": "\xff\xfe"}'])
def test_a_file_that_cannot_be_read_is_skipped_with_a_warning(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, content: bytes
) -> None:
    path = _write_state(tmp_path, {})
    path.write_bytes(content)

    with caplog.at_level(logging.WARNING, logger="herdr_routines.pipeline_state"):
        assert runs_in_flight(tmp_path, tmp_path / "reports") == []
        assert read_run(path) is None

    assert str(path) in caplog.text


def test_a_linked_worktree_is_listed_once(tmp_path: Path) -> None:
    path = _write_state(tmp_path, {"run_id": RUN_ID})
    (tmp_path / "auto-pipeline-link").symlink_to(path.parent)

    runs = runs_in_flight(tmp_path, tmp_path / "reports")

    assert [r.state_path for r in runs] == [path]


def test_no_runs_without_a_worktrees_directory(tmp_path: Path) -> None:
    assert runs_in_flight(tmp_path / "nope", tmp_path / "reports") == []


def test_both_casings_of_the_directory_are_found(tmp_path: Path) -> None:
    """herdr lowercases the branch into the directory name; callers pass the run id."""
    lowered = _write_state(tmp_path, {}, directory=f"auto-pipeline-{RUN_ID.lower()}")

    found = state_path(tmp_path, RUN_ID)

    assert found is not None and found.samefile(lowered)
    assert state_path(tmp_path, "20990101T000000Z") is None


def test_a_branch_is_in_flight_until_its_run_has_a_report() -> None:
    """On this (temporary) host: `gc` and `babysit-prs` ask with the branch alone."""
    root = Path.home() / ".herdr" / "worktrees" / "herdr-routines"
    _write_state(root, {"run_id": RUN_ID})  # no branch: derived from the run id
    assert branch_in_flight(BRANCH)
    assert not branch_in_flight("auto/pipeline-20990101T000000Z")
    assert not branch_in_flight("auto/real-job-20260820T000000Z")

    reports = Path(os.environ["HERDR_PLUGIN_STATE_DIR"]) / "reports"
    reports.mkdir(parents=True)
    (reports / f"pipeline-{RUN_ID}.md").write_text("## Outcome: ok\n")

    assert not branch_in_flight(BRANCH)


# -- which stages ran in their own session (design.md G-17) ----------------------------


def _sessions_issue(tmp_path: Path, **keys: object) -> str | None:
    """What a run whose state file holds `keys` reports about its sessions. No run id:
    faked sessions are reported even so."""
    run = read_run(_write_state(tmp_path, keys))
    assert run is not None and run.run_id == ""
    return run.sessions_issue


def test_distinct_real_session_ids_are_accepted(tmp_path: Path) -> None:
    sessions = {
        "1": "ses_f9f8186e3ffeY07GblyzaVJP01",
        "2": "ses_f9f7ee0e7ffeEXZ9pkSIMNPhmC",
        "3": "ses_f9a578e4effegxE5jPbimAei1R",
        "4": "ses_f9a446f22ffe4EQX3KWOAwetPz",
        "6": "ses_b2c3d4e5f6a1b2c3d4e5f6a1b2",
        # Stage 7 reuses stage 4's session by declaration.
        "7": "ses_f9a446f22ffe4EQX3KWOAwetPz",
    }
    assert _sessions_issue(tmp_path, current_stage=7, stage_sessions=sessions) is None


def test_placeholder_session_ids_are_reported(tmp_path: Path) -> None:
    # Real 2026-09-06 / 2026-09-07 fabrications.
    faked = {
        "1": "ses_f87fc2c5_fake1",
        "2": "ses_f87fc2c5_fake2",
        "3": "ses_f87fc2c5_fake3",
    }
    issue = _sessions_issue(tmp_path, current_stage=3, stage_sessions=faked)
    assert issue is not None and "placeholder" in issue


def test_a_session_reused_across_stages_is_reported(tmp_path: Path) -> None:
    reused = {
        "1": "ses_f9f8186e3ffeY07GblyzaVJP01",
        "2": "ses_f9f8186e3ffeY07GblyzaVJP01",
    }
    issue = _sessions_issue(tmp_path, current_stage=2, stage_sessions=reused)
    assert issue is not None and "reuses" in issue


def test_a_stage_without_a_session_is_reported(tmp_path: Path) -> None:
    incomplete = {
        "1": "ses_f9f8186e3ffeY07GblyzaVJP01",
        "2": "ses_f9f7ee0e7ffeEXZ9pkSIMNPhmC",
    }
    issue = _sessions_issue(tmp_path, current_stage=6, stage_sessions=incomplete)
    assert issue is not None and "unverified" in issue


def test_a_bogus_key_does_not_pad_a_missing_stage(tmp_path: Path) -> None:
    """Right count, wrong stages: stage 2 recorded nothing, key "9" maps to no stage."""
    padded = {
        "1": "ses_f9f8186e3ffeY07GblyzaVJP01",
        "9": "ses_f9f7ee0e7ffeEXZ9pkSIMNPhmC",
    }
    issue = _sessions_issue(tmp_path, current_stage=2, stage_sessions=padded)
    assert issue is not None and "stage(s) 2" in issue


def test_a_missing_sessions_key_is_reported(tmp_path: Path) -> None:
    assert _sessions_issue(tmp_path, current_stage=3) is not None


def test_agents_of_run_keeps_only_this_runs_stage_agents() -> None:
    """The watchdog closes what this returns, so a routine job's `rt-` agent and another
    run's `pl-` agent must not be in it. herdr lowercases agent names."""
    run_id = "20261001T050000Z"
    agents = {
        "pl-1-20261001t050000z": "w6E:p1",
        "pl-5-20261001t050000z": "w6E:p4",
        "pl-1-20260930t050000z": "w5:p1",
        "rt-babysit-prs-pr141-20261001t050000z": "w2G:pF",
    }

    assert agents_of_run(agents, run_id) == {
        "pl-1-20261001t050000z": "w6E:p1",
        "pl-5-20261001t050000z": "w6E:p4",
    }
