"""The rules of `validate`, at the interface of the module that holds them: a loaded config
goes in, findings come out. What the command prints and returns is in test_cli.py."""

import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from herdr_routines.config import GateCheck, Job, RoutinesConfig
from herdr_routines.config_file import load_config
from herdr_routines.validate import ConfigFinding, check_config


def unit_problems(config: RoutinesConfig, unit: Path) -> list[str]:
    """The errors `check_config` pins on the systemd unit itself, not on a job."""
    return [
        finding.message
        for finding in check_config(config, systemd_unit=unit)
        if finding.severity == "error" and finding.message.startswith(f"{unit}: ")
    ]


def _check(config_path: Path) -> list[ConfigFinding]:
    """Load `config_path` and check it on a host with no systemd unit."""
    unit = config_path.parent / "does-not-exist.service"
    return check_config(load_config(config_path), systemd_unit=unit)


def _errors(findings: list[ConfigFinding]) -> str:
    return "\n".join(f.message for f in findings if f.severity == "error")


def _warnings(findings: list[ConfigFinding]) -> str:
    return "\n".join(f.message for f in findings if f.severity == "warning")


def _jobs_d_warnings(tmp_path: Path, files: dict[str, str]) -> str:
    jobs_dir = tmp_path / "jobs.d"
    jobs_dir.mkdir(parents=True)
    for name, content in files.items():
        (jobs_dir / name).write_text(content)
    return _warnings(_check(jobs_dir))


def make_job(tmp_path: Path, timeout_ms: int, name: str = "a") -> Job:
    return Job(
        name=name,
        enabled=True,
        cron="0 3 * * *",
        repo=tmp_path,
        workspace="worktree",
        base="main",
        agent_kind="claude",
        model=None,
        prompt="",
        timeout_ms=timeout_ms,
        start_timeout_ms=30_000,
        catch_up_minutes=120,
        timezone="UTC",
        on_missed="log",
    )


def test_missing_unit_file_is_skipped_silently(tmp_path: Path) -> None:
    config = RoutinesConfig(jobs=(make_job(tmp_path, 1000),))
    assert unit_problems(config, tmp_path / "does-not-exist.service") == []


def test_no_jobs_skips_the_check_even_if_unit_exists(tmp_path: Path) -> None:
    unit = tmp_path / "x.service"
    unit.write_text("[Service]\nTimeoutStartSec=infinity\n")
    assert unit_problems(RoutinesConfig(jobs=()), unit) == []


def test_infinity_is_flagged_even_when_a_comment_mentions_infinity(
    tmp_path: Path,
) -> None:
    """Regression: an explanatory comment saying '# ...TimeoutStartSec=infinity is a trap...'
    must not itself be treated as the directive (real bug hit while writing the actual unit
    file shipped in deploy/systemd/)."""
    unit = tmp_path / "x.service"
    unit.write_text(
        "[Service]\n"
        "# the naive choice is TimeoutStartSec=infinity but that's a trap\n"
        "TimeoutStartSec=3030\n"
    )
    config = RoutinesConfig(jobs=(make_job(tmp_path, 2_700_000),))
    assert unit_problems(config, unit) == []


def test_actual_infinity_directive_is_flagged(tmp_path: Path) -> None:
    unit = tmp_path / "x.service"
    unit.write_text("[Service]\nTimeoutStartSec=infinity\n")
    config = RoutinesConfig(jobs=(make_job(tmp_path, 1000),))
    problems = unit_problems(config, unit)
    assert len(problems) == 1
    assert "infinity" in problems[0]


def test_too_small_timeout_is_flagged(tmp_path: Path) -> None:
    unit = tmp_path / "x.service"
    unit.write_text("[Service]\nTimeoutStartSec=100\n")
    config = RoutinesConfig(
        jobs=(make_job(tmp_path, 2_700_000),)
    )  # (2700s + 30s start) + 300s margin = 3030s
    problems = unit_problems(config, unit)
    assert len(problems) == 1
    assert "3030" in problems[0]


def test_sufficient_timeout_passes(tmp_path: Path) -> None:
    unit = tmp_path / "x.service"
    unit.write_text("[Service]\nTimeoutStartSec=3030\n")
    config = RoutinesConfig(jobs=(make_job(tmp_path, 2_700_000),))
    assert unit_problems(config, unit) == []


def test_sums_timeouts_across_enabled_jobs(tmp_path: Path) -> None:
    """A tick can run every due job sequentially in one invocation, so the required
    TimeoutStartSec is the sum across jobs, not just the largest one."""
    unit = tmp_path / "x.service"
    unit.write_text("[Service]\nTimeoutStartSec=1420\n")
    config = RoutinesConfig(
        jobs=(make_job(tmp_path, 60_000, "small"), make_job(tmp_path, 1_000_000, "big"))
    )
    # small: 60s + 30s start = 90s; big: 1000s + 30s start = 1030s; sum = 1120s + 300s = 1420s
    assert unit_problems(config, unit) == []


def test_auto_fix_job_counts_max_prs_per_tick_worst_case(tmp_path: Path) -> None:
    """A gated tick dispatches up to max_workers_per_tick fix workers sequentially,
    each bounded by timeout_ms plus the job start timeout — the systemd
    check must budget for that, not just the job's own timeout_ms."""
    unit = tmp_path / "x.service"
    af_job = replace(
        make_job(tmp_path, 60_000, "afix"),  # job.timeout_ms = 60s
        checks=(GateCheck(kind="pr_health"),),
        target="pr",
        max_workers_per_tick=3,
        kind="gated",
    )
    config = RoutinesConfig(jobs=(af_job,))
    # pr-target: 30s start + 60s gate_slop + 120s pr_health timeout + 3*60s workers
    # + 3*120s workers re-run checks = 750s + 300s margin = 1050s
    unit.write_text("[Service]\nTimeoutStartSec=1050\n")
    assert unit_problems(config, unit) == []

    unit.write_text("[Service]\nTimeoutStartSec=500\n")
    problems = unit_problems(config, unit)
    assert len(problems) == 1
    assert "1050" in problems[0]


def unit_warnings(config: RoutinesConfig, unit: Path) -> list[str]:
    """The warnings `check_config` pins on the systemd unit itself."""
    return [
        finding.message
        for finding in check_config(config, systemd_unit=unit)
        if finding.severity == "warning" and finding.message.startswith(f"{unit}: ")
    ]


@pytest.mark.parametrize(
    ("timeout_start_sec", "errors", "warnings"),
    [(1049, 1, 0), (1050, 0, 1), (1109, 0, 1), (1110, 0, 0)],
    ids=["below_budget", "at_budget", "one_short_of_every_start", "every_start"],
)
def test_a_unit_that_skips_a_pr_gates_later_agent_starts_is_warned(
    tmp_path: Path, timeout_start_sec: int, errors: int, warnings: int
) -> None:
    """A PR gate starts one agent per worker, and the required budget counts one start.
    Raising the requirement would fail configs that pass today, so it only warns."""
    pr_gate = replace(
        make_job(tmp_path, 60_000, "afix"),  # 30s to start an agent
        checks=(GateCheck(kind="pr_health"),),
        target="pr",
        max_workers_per_tick=3,
        kind="gated",
    )
    disabled = replace(pr_gate, name="off", enabled=False, max_workers_per_tick=50)
    unit = tmp_path / "x.service"
    unit.write_text(f"[Service]\nTimeoutStartSec={timeout_start_sec}\n")
    config = RoutinesConfig(jobs=(pr_gate, disabled))

    assert len(unit_problems(config, unit)) == errors
    found = unit_warnings(config, unit)
    assert len(found) == warnings
    assert all("1110s" in message for message in found)


def test_a_base_gate_has_one_worker_and_no_later_starts(tmp_path: Path) -> None:
    base_gate = replace(
        make_job(tmp_path, 60_000, "green"),
        checks=(GateCheck(kind="command", command="make"),),
        target="base",
        max_workers_per_tick=3,
        kind="gated",
    )
    unit = tmp_path / "x.service"
    # 30s start + 60s gate_slop + 120s check + 60s run = 270s, + 300s margin
    unit.write_text("[Service]\nTimeoutStartSec=570\n")
    config = RoutinesConfig(jobs=(base_gate,))

    assert unit_problems(config, unit) == []
    assert unit_warnings(config, unit) == []


def test_systemd_timeout_skips_pipeline_job(tmp_path: Path) -> None:
    """kind: pipeline never runs in the tick process (issue 026) — a large default
    timeout_ms must not inflate the required TimeoutStartSec."""
    unit = tmp_path / "x.service"
    unit.write_text("[Service]\nTimeoutStartSec=90\n")
    pipeline_job = replace(
        make_job(tmp_path, 25_200_000, "nightly-pipeline"),  # would dominate if counted
        kind="pipeline",
        catch_up_minutes=0,
        deadline_ms=25_200_000,
        prompt_file="docs/pipeline/orchestrator-prompt.md",
    )
    plain_job = make_job(
        tmp_path, 60_000, "small"
    )  # 60s + 30s start = 90s + 300s margin
    config = RoutinesConfig(jobs=(pipeline_job, plain_job))
    unit.write_text("[Service]\nTimeoutStartSec=390\n")
    assert unit_problems(config, unit) == []

    unit.write_text("[Service]\nTimeoutStartSec=100\n")
    problems = unit_problems(config, unit)
    assert len(problems) == 1
    assert "390" in problems[0]


def test_missing_directive_is_flagged(tmp_path: Path) -> None:
    unit = tmp_path / "x.service"
    unit.write_text("[Service]\nExecStart=/bin/true\n")
    config = RoutinesConfig(jobs=(make_job(tmp_path, 1000),))
    problems = unit_problems(config, unit)
    assert len(problems) == 1
    assert "no TimeoutStartSec" in problems[0]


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


def test_validate_accepts_a_plain_clone_as_worktree_repo(tmp_path: Path) -> None:
    """Regression: `herdr worktree create --cwd <repo>` creates a *new* linked worktree
    elsewhere from `repo` — confirmed empirically against a live herdr server — so `repo` does
    not need to already be one itself. A plain clone's `.git` is a directory, not a file."""
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    config_path = _write_worktree_job_config(tmp_path, repo)
    findings = _check(config_path)
    assert _errors(findings) == ""


def test_validate_accepts_an_already_linked_worktree_as_worktree_repo(
    tmp_path: Path,
) -> None:
    """The previously-only-accepted shape must keep working: a linked worktree's `.git` is a
    file (a pointer to the real gitdir), not a directory."""
    repo = tmp_path / "repo"
    repo.mkdir(parents=True)
    (repo / ".git").write_text("gitdir: /elsewhere/.git/worktrees/repo\n")
    config_path = _write_worktree_job_config(tmp_path, repo)
    findings = _check(config_path)
    assert _errors(findings) == ""


def test_validate_rejects_a_worktree_repo_with_no_git_at_all(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir(parents=True)
    config_path = _write_worktree_job_config(tmp_path, repo)
    findings = _check(config_path)
    assert "not a git repository" in _errors(findings)


def test_validate_warns_when_prompt_never_writes_the_report(tmp_path: Path) -> None:
    """Live on the Pi (2026-08-23): a job whose prompt never mentions $ROUTINE_REPORT ran
    green through the whole pipeline and still failed with no_report — validate must flag
    that up front instead."""
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    config_path = tmp_path / "jobs.yaml"
    config_path.write_text(
        f"version: 1\n"
        f"jobs:\n"
        f"  - name: a\n"
        f"    cron: '0 3 * * *'\n"
        f"    repo: {repo}\n"
        f"    workspace: worktree\n"
        f"    prompt: Review the oldest PR and stop.\n"
    )
    findings = _check(config_path)
    assert _errors(findings) == ""
    assert "$ROUTINE_REPORT" in _warnings(findings)


def test_validate_stays_silent_when_prompt_targets_the_report(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    config_path = tmp_path / "jobs.yaml"
    config_path.write_text(
        f"version: 1\n"
        f"jobs:\n"
        f"  - name: a\n"
        f"    cron: '0 3 * * *'\n"
        f"    repo: {repo}\n"
        f"    workspace: worktree\n"
        f"    prompt: Write your findings to $ROUTINE_REPORT.\n"
    )
    findings = _check(config_path)
    assert _errors(findings) == ""
    assert "$ROUTINE_REPORT" not in _warnings(findings)


def test_validate_pipeline_job_suppresses_report_warning(tmp_path: Path) -> None:
    """A kind: pipeline job has no prompt: each stage has its own in pipeline_stages.py. The
    $ROUTINE_REPORT warning must not fire for it."""
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    config_path = tmp_path / "jobs.yaml"
    config_path.write_text(
        f"version: 1\n"
        f"jobs:\n"
        f"  - name: nightly-pipeline\n"
        f"    cron: '0 2 * * *'\n"
        f"    repo: {repo}\n"
        f"    kind: pipeline\n"
        f"    deadline_ms: 25200000\n"
    )
    findings = _check(config_path)
    assert _errors(findings) == ""
    err = _warnings(findings)
    assert "$ROUTINE_REPORT" not in err
    assert "prompt is empty" not in err


def test_validate_pipeline_workspace_na_repo_is_clone(tmp_path: Path) -> None:
    """validate treats `workspace` as N/A for kind: pipeline and always checks `repo` as
    a plain git clone (the parent the orchestrator branches its own worktree from),
    regardless of the (unused, possibly defaults.yaml-inherited) workspace value."""
    repo = tmp_path / "repo"  # deliberately NOT a git repo
    repo.mkdir()
    config_path = tmp_path / "jobs.yaml"
    config_path.write_text(
        f"version: 1\n"
        f"jobs:\n"
        f"  - name: nightly-pipeline\n"
        f"    cron: '0 2 * * *'\n"
        f"    repo: {repo}\n"
        f"    kind: pipeline\n"
        f"    prompt_file: orchestrator-prompt.md\n"
        f"    deadline_ms: 25200000\n"
    )
    findings = _check(config_path)
    assert "not a git repository" in _errors(findings)


def test_validate_warns_about_a_pipeline_prompt_file_and_never_opens_it(
    tmp_path: Path,
) -> None:
    """A warning only: live job files still set the key, and `self-update` runs `validate`
    before it deploys (issue 123)."""
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    config_path = tmp_path / "jobs.yaml"
    config_path.write_text(
        f"version: 1\n"
        f"jobs:\n"
        f"  - name: nightly-pipeline\n"
        f"    cron: '0 2 * * *'\n"
        f"    repo: {repo}\n"
        f"    kind: pipeline\n"
        f"    prompt_file: does-not-exist.md\n"
        f"    deadline_ms: 25200000\n"
    )
    findings = _check(config_path)
    assert _errors(findings) == ""
    assert (
        "nightly-pipeline: sets 'prompt_file' but kind pipeline does not read it"
        in _warnings(findings)
    )


def test_validate_does_not_warn_for_disabled_job_missing_report(tmp_path: Path) -> None:
    """Blocking review finding on PR #18: the $ROUTINE_REPORT warning must not fire for
    disabled jobs — disabling is the natural mitigation for a known-broken prompt."""
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    config_path = tmp_path / "jobs.yaml"
    config_path.write_text(
        f"version: 1\n"
        f"jobs:\n"
        f"  - name: a\n"
        f"    cron: '0 3 * * *'\n"
        f"    repo: {repo}\n"
        f"    workspace: worktree\n"
        f"    enabled: false\n"
        f"    prompt: Review the oldest PR and stop.\n"
    )
    findings = _check(config_path)
    assert _errors(findings) == ""
    assert "$ROUTINE_REPORT" not in _warnings(findings)


def test_validate_empty_prompt_gets_distinct_warning(tmp_path: Path) -> None:
    """Non-blocking finding on PR #18: an omitted/empty prompt is no prompt
    and fails earlier as agent_prompt_failed, so the misdiagnosis as no_report is fixed."""
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    config_path = tmp_path / "jobs.yaml"
    # Omit prompt entirely: `Job.prompt` stays None.
    config_path.write_text(
        f"version: 1\n"
        f"jobs:\n"
        f"  - name: a\n"
        f"    cron: '0 3 * * *'\n"
        f"    repo: {repo}\n"
        f"    workspace: worktree\n"
    )
    findings = _check(config_path)
    assert _errors(findings) == ""
    err = _warnings(findings)
    assert "$ROUTINE_REPORT" in err
    assert "prompt is empty" in err
    assert "no_report" not in err


def test_validate_whitespace_prompt_gets_empty_warning(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    config_path = tmp_path / "jobs.yaml"
    config_path.write_text(
        f"version: 1\n"
        f"jobs:\n"
        f"  - name: a\n"
        f"    cron: '0 3 * * *'\n"
        f"    repo: {repo}\n"
        f"    workspace: worktree\n"
        f'    prompt: "   "\n'
    )
    findings = _check(config_path)
    assert _errors(findings) == ""
    err = _warnings(findings)
    assert "prompt is empty" in err


def test_validate_disabled_empty_prompt_stays_silent(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    config_path = tmp_path / "jobs.yaml"
    config_path.write_text(
        f"version: 1\n"
        f"jobs:\n"
        f"  - name: a\n"
        f"    cron: '0 3 * * *'\n"
        f"    repo: {repo}\n"
        f"    workspace: worktree\n"
        f"    enabled: false\n"
    )
    findings = _check(config_path)
    assert _errors(findings) == ""
    assert "$ROUTINE_REPORT" not in _warnings(findings)


def test_validate_gated_job_with_empty_prompt_stays_silent(tmp_path: Path) -> None:
    """A gated job dispatches fix workers with the built-in prompt template and never
    writes $ROUTINE_REPORT (it writes per-PR reports), so an empty prompt is legitimate —
    validate must not warn about it."""
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    config_path = tmp_path / "jobs.yaml"
    config_path.write_text(
        f"version: 1\n"
        f"jobs:\n"
        f"  - name: babysit-prs\n"
        f"    cron: '*/10 * * * *'\n"
        f"    repo: {repo}\n"
        f"    workspace: worktree\n"
        f"    kind: gated\n"
        f"    checks:\n"
        f"      - pr_health:\n"
        f"    max_workers_per_tick: 3\n"
        f"    max_attempts_per_target: 3\n"
    )
    findings = _check(config_path)
    assert _errors(findings) == ""
    err = _warnings(findings)
    assert "prompt is empty" not in err
    assert "$ROUTINE_REPORT" not in err


def test_validate_warns_on_tiny_history_max_bytes(tmp_path: Path) -> None:
    """Acceptance 16: `history_max_bytes` below 1 MiB is a warning, not an error. It is legal
    — it just rolls the log on essentially every tick, and `validate` is the only place anyone
    would notice before wondering why the state dir is full of rolls. Same posture as the
    `$ROUTINE_REPORT` warnings: a warning finding, never an error.

    A value at or above 1 MiB must stay silent, or the warning is noise on every run — and
    so must an unset threshold, which means no rotation at all.
    """
    config_path = tmp_path / "jobs.yaml"

    config_path.write_text(
        "version: 1\nretention:\n  history_max_bytes: 4096\njobs: []\n"
    )
    findings = _check(config_path)
    assert _errors(findings) == ""
    err = _warnings(findings)
    assert "history_max_bytes" in err

    config_path.write_text(
        "version: 1\nretention:\n  history_max_bytes: 1048576\njobs: []\n"
    )
    findings = _check(config_path)
    assert _errors(findings) == ""
    assert "history_max_bytes" not in _warnings(findings)

    config_path.write_text("version: 1\nretention: {}\njobs: []\n")
    findings = _check(config_path)
    assert _errors(findings) == ""
    assert "history_max_bytes" not in _warnings(findings)


def test_validate_warns_code_review_without_review_posted(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    job = (
        f"cron: '0 3 * * *'\nrepo: {repo}\n"
        "prompt: run /code-review on the PR and write $ROUTINE_REPORT\n"
    )
    err = _jobs_d_warnings(tmp_path / "w", {"a.yaml": "name: a\n" + job})
    assert "a: prompt runs /code-review but verify lacks review_posted" in err

    err = _jobs_d_warnings(
        tmp_path / "ok", {"a.yaml": "name: a\nverify: [review_posted]\n" + job}
    )
    assert "review_posted" not in err


def test_validate_warns_inherited_verify_on_non_routine_kind(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    err = _jobs_d_warnings(
        tmp_path,
        {
            "defaults.yaml": "verify: [report_wellformed]\n",
            "g.yaml": f"name: g\ncron: '0 3 * * *'\nrepo: {repo}\nkind: gated\n"
            "checks:\n  - command: 'true'\n",
            "r.yaml": "name: r\ncron: '0 3 * * *'\nkind: review\nselect: [author]\n",
            "a.yaml": f"name: a\ncron: '0 3 * * *'\nrepo: {repo}\n"
            "prompt: write $ROUTINE_REPORT\n",
        },
    )
    assert (
        "g: inherits verify from defaults but kind gated does not honor it yet "
        "(issue 071 phase A)"
    ) in err
    assert "a: inherits verify" not in err
    # `kind: review` fixes its own gate, so the default is overridden, not warned about.
    assert "r: inherits verify" not in err


def test_repo_url_validate_skips_existence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """repository jobs skip repo.exists()/.git hard errors in validate, warn instead."""
    monkeypatch.setenv("HERDR_PLUGIN_STATE_DIR", str(tmp_path / "state"))
    jobs_dir = tmp_path / "jobs.d"
    jobs_dir.mkdir()
    (jobs_dir / "repo-job.yaml").write_text(
        "name: repo-job\ncron: '0 3 * * *'\nrepository: https://github.com/org/repo.git\n"
    )
    findings = _check(jobs_dir)
    assert _errors(findings) == ""
    assert "repo-job: repository job not yet cloned" in _warnings(findings)


def test_validate_warns_about_triggers_that_never_fire(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    base = f"repo: {repo}\nprompt: write $ROUTINE_REPORT\n"
    err = _jobs_d_warnings(
        tmp_path,
        {
            "idle.yaml": "name: idle\ntrigger: {request: false}\n" + base,
            "muted.yaml": "name: muted\ntrigger: {request: true}\nenabled: false\n"
            + base,
        },
    )
    assert "idle: no trigger (cron, event or request)" in err
    assert "muted: request: true but enabled: false" in err


def test_check_config_lists_warnings_then_errors_with_load_errors_first(
    tmp_path: Path,
) -> None:
    """The order `validate` prints in. A file the loader skipped comes before what the rules
    say about the jobs that did load."""
    jobs_dir = tmp_path / "jobs.d"
    jobs_dir.mkdir()
    (jobs_dir / "a.yaml").write_text(
        f"name: a\ncron: '0 3 * * *'\nrepo: {tmp_path / 'gone'}\n"
    )
    (jobs_dir / "z-bad.yaml").write_text("name: z-bad\nbogus: 1\n")

    findings = _check(jobs_dir)

    assert [(f.severity, f.message.split(":")[0]) for f in findings] == [
        ("warning", "a"),
        ("error", "z-bad.yaml"),
        ("error", "a"),
    ]


def test_importing_the_job_types_loads_no_parser() -> None:
    """A module that only needs a `Job` must not load the YAML or cron parser. Run in a fresh
    process: this one has them loaded already."""
    code = (
        "import sys, herdr_routines.config\n"
        "parsers = {'yaml', 'croniter', 'herdr_routines.config_file'}\n"
        "print(sorted(parsers & sys.modules.keys()))"
    )
    loaded = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    assert loaded.stdout == "[]\n"


def test_validate_warns_about_a_fallback_model_that_is_never_used(
    tmp_path: Path,
) -> None:
    """Issue 109: each of these jobs would look covered against a quota wall and is not.
    A warning only: `self-update` runs `validate` before it deploys."""
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / "spec.md").write_text("spec")
    routine = f"cron: '0 3 * * *'\nrepo: {repo}\nprompt: write $ROUTINE_REPORT\n"
    files = {
        "defaults.yaml": "agent_kind: opencode\nfallback_model: vendor/second\n",
        "pipe.yaml": f"name: pipe\ncron: '0 3 * * *'\nrepo: {repo}\nkind: pipeline\n"
        "prompt_file: spec.md\ndeadline_ms: 3600000\n",
        "many.yaml": "name: many\nkind: review\nselect: [author]\ncron: '0 3 * * *'\n",
        "same.yaml": "name: same\nmodel: vendor/second\n" + routine,
        "blind.yaml": "name: blind\nfailure_markers: []\n" + routine,
        "other.yaml": "name: other\nagent_kind: gemini\n" + routine,
        "works.yaml": "name: works\nmodel: vendor/first\n" + routine,
    }
    jobs_dir = tmp_path / "jobs.d"
    jobs_dir.mkdir()
    for name, content in files.items():
        (jobs_dir / name).write_text(content)

    findings = _check(jobs_dir)

    assert _errors(findings) == ""
    warnings = _warnings(findings)
    for expected in (
        "pipe: fallback_model is never used: kind pipeline",
        "many: fallback_model is never used: pick my_open_prs",
        "same: fallback_model is never used: it is the job's own model",
        "blind: fallback_model is never used: failure_markers is empty",
        "other: inherits fallback_model from defaults but agent_kind gemini",
    ):
        assert expected in warnings
    assert "works:" not in warnings
