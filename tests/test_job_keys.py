"""What a job file may set, per kind: the declarations on `Job` and the loader's rules.

Each rule here was one the hand-written lists enforced before the declarations replaced
them (issue 114), so a config that loads on a host today keeps loading.
"""

import ast
import dataclasses
import inspect
from pathlib import Path

import pytest
import yaml

from herdr_routines import config_file
from herdr_routines.config import JOB_KEY, Job, default_repos_dir
from herdr_routines.config_file import load_config, load_config_dir
from herdr_routines.validate import check_config

CRON = "0 3 * * *"
REPO = "/srv/checkout"
DEPLOY = Path(__file__).resolve().parent.parent / "deploy"

# The smallest job file of each kind, as written.
MINIMAL: dict[str, dict[str, object]] = {
    "routine": {"cron": CRON, "repo": REPO},
    "gated": {
        "cron": CRON,
        "repo": REPO,
        "kind": "gated",
        "checks": [{"pr_health": 1}],
    },
    "pipeline": {
        "cron": CRON,
        "repo": REPO,
        "kind": "pipeline",
        "deadline_ms": 1000,
    },
    "audit": {
        "cron": CRON,
        "repo": REPO,
        "kind": "audit",
        "audit": {"skill": "type-health"},
    },
    "review": {"cron": CRON, "kind": "review", "select": ["author"]},
}

# A gated job with this check is started by the event, not by its cron (issue 077).
EVENT_CHECK = {"github_event": {"query": "prs:labels", "match": {"label": "ready"}}}


def load(
    tmp_path: Path,
    kind: str,
    extra: dict[str, object] | None = None,
    *,
    defaults: dict[str, object] | None = None,
) -> tuple[Job | None, str]:
    """Load one job of `kind` from a jobs.d/ directory: the job, or why it did not load."""
    directory = tmp_path / "jobs.d"
    directory.mkdir(exist_ok=True)
    written = {**MINIMAL[kind], **(extra or {})}
    if "trigger" in written:
        del written["cron"]  # the short form of the same key
    (directory / "nightly.yaml").write_text(yaml.safe_dump(written))
    if defaults is not None:
        (directory / "defaults.yaml").write_text(yaml.safe_dump(defaults))
    loaded = load_config_dir(directory)
    return loaded.job("nightly"), "\n".join(loaded.errors)


def loaded_job(
    tmp_path: Path,
    kind: str,
    extra: dict[str, object] | None = None,
    *,
    defaults: dict[str, object] | None = None,
) -> Job:
    job, error = load(tmp_path, kind, extra, defaults=defaults)
    assert job is not None, error
    return job


@pytest.mark.parametrize("kind", MINIMAL)
def test_the_minimal_job_of_each_kind_loads(tmp_path: Path, kind: str) -> None:
    loaded_job(tmp_path, kind)


def test_the_loader_gives_job_every_field_the_declarations_leave_to_it() -> None:
    """A `resolved` key the loader never gives to `Job` would be accepted in a job file
    and then ignored. The plain keys are set from the declarations."""
    tree = ast.parse(Path(inspect.getfile(config_file)).read_text())
    given = {
        keyword.arg
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id in ("Job", "replace")
        for keyword in node.keywords
    }
    missing = {
        f.name
        for f in dataclasses.fields(Job)
        if JOB_KEY not in f.metadata or f.metadata[JOB_KEY].resolved
    } - given
    assert missing == set()


@pytest.mark.parametrize(
    ("kind", "key", "value", "reason"),
    [
        ("review", "repo", REPO, "is not applicable to kind: review"),
        ("review", "repository", "git@h:o/r.git", "is not applicable to kind: review"),
        ("review", "workspace", "root", "is not applicable to kind: review"),
        ("review", "checks", [], "is not applicable to kind: review"),
        ("review", "verify", [], "is fixed by kind: review"),
        ("review", "pick", None, "is fixed by kind: review"),
        ("review", "max_targets_per_run", 2, "is not applicable to kind: review"),
        ("audit", "max_workers_per_tick", 2, "is not applicable to kind: audit"),
        ("pipeline", "workspace", "worktree", "is not applicable to kind: pipeline"),
        ("pipeline", "catch_up_minutes", 60, "is not applicable to kind: pipeline"),
        ("routine", "audit", None, "requires kind: audit"),
        ("gated", "audit", None, "requires kind: audit"),
        ("pipeline", "audit", None, "requires kind: audit"),
        ("review", "audit", None, "requires kind: audit"),
    ],
)
def test_a_key_the_kind_cannot_take_is_refused_by_its_presence(
    tmp_path: Path, kind: str, key: str, value: object, reason: str
) -> None:
    job, error = load(tmp_path, kind, {key: value})

    assert job is None
    assert f"'{key}' {reason}" in error


def test_a_refused_key_inherited_from_defaults_is_not_refused(tmp_path: Path) -> None:
    """`defaults.yaml` is shared, so it must not invalidate every job of one kind."""
    shared: dict[str, object] = {"workspace": "root", "catch_up_minutes": 5}

    pipeline = loaded_job(tmp_path, "pipeline", defaults=shared)
    assert pipeline.catch_up_minutes == 60
    assert loaded_job(tmp_path, "review", defaults=shared).workspace == "worktree"


@pytest.mark.parametrize(
    ("kind", "key", "value", "reason"),
    [
        ("pipeline", "catch_up_minutes", -1, "must be a non-negative integer"),
        ("review", "workspace", "nowhere", "must be one of"),
    ],
)
def test_an_inherited_value_the_kind_overrides_is_still_checked(
    tmp_path: Path, kind: str, key: str, value: object, reason: str
) -> None:
    job, error = load(tmp_path, kind, defaults={key: value})

    assert job is None
    assert f"'{key}' {reason}" in error


@pytest.mark.parametrize(
    ("kind", "key", "value"),
    [
        ("routine", "checks", []),
        ("pipeline", "checks", None),
        ("audit", "checks", []),
        ("gated", "verify", []),
        ("pipeline", "verify", None),
        ("gated", "pick", None),
        ("audit", "pick", None),
    ],
)
def test_an_empty_value_loads_where_a_real_one_is_refused(
    tmp_path: Path, kind: str, key: str, value: object
) -> None:
    loaded_job(tmp_path, kind, {key: value})


@pytest.mark.parametrize("kind", ["routine", "gated", "pipeline", "review"])
@pytest.mark.parametrize(
    "key", ["max_findings_per_dispatch", "ledger_retention_days", "adopt_baseline"]
)
def test_the_audit_numbers_are_not_read_outside_kind_audit(
    tmp_path: Path, kind: str, key: str
) -> None:
    job = loaded_job(tmp_path, kind, {key: "nonsense"})

    assert (
        getattr(job, key) == {f.name: f.default for f in dataclasses.fields(Job)}[key]
    )


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("max_findings_per_dispatch", 0),
        ("ledger_retention_days", "long"),
        ("adopt_baseline", 1),
    ],
)
def test_kind_audit_checks_its_numbers(tmp_path: Path, key: str, value: object) -> None:
    job, error = load(tmp_path, "audit", {key: value})

    assert job is None
    assert f"'{key}' must be" in error


def test_kind_audit_checks_the_merged_workspace_and_target(tmp_path: Path) -> None:
    job, error = load(tmp_path, "audit", defaults={"workspace": "root"})
    assert job is None
    assert "'workspace' must be 'worktree' for kind: audit" in error

    (tmp_path / "jobs.d" / "defaults.yaml").unlink()
    job, error = load(tmp_path, "audit", {"target": "pr"})
    assert job is None
    assert "'target' must be 'base' for kind: audit" in error


@pytest.mark.parametrize(
    ("kind", "key"), [("routine", "prompt"), ("audit", "fix_prompt")]
)
def test_an_absent_or_empty_prompt_is_none_and_a_null_one_is_an_error(
    tmp_path: Path, kind: str, key: str
) -> None:
    assert getattr(loaded_job(tmp_path, kind), key) is None
    assert getattr(loaded_job(tmp_path, kind, {key: ""}), key) is None

    job, error = load(tmp_path, kind, {key: None})
    assert job is None
    assert f"'{key}' must be a string" in error


def test_kind_review_takes_its_workspace_cap_and_budget_from_the_kind(
    tmp_path: Path,
) -> None:
    job = loaded_job(tmp_path, "review", {"max_workers_per_tick": 5})

    assert (job.kind, job.pick, job.verify) == (
        "routine",
        "my_open_prs",
        ("review_posted",),
    )
    assert job.repo == default_repos_dir()
    assert job.workspace == "worktree"
    assert job.max_targets_per_run == 5
    assert job.max_attempts_per_target == 1


def test_reviewing_my_prs_defaults_the_attempt_budget_to_one(tmp_path: Path) -> None:
    picks: dict[str, object] = {"pick": "my_open_prs", "select": ["author"]}

    assert loaded_job(tmp_path, "routine", picks).max_attempts_per_target == 1
    explicit = loaded_job(tmp_path, "routine", {**picks, "max_attempts_per_target": 4})
    assert explicit.max_attempts_per_target == 4
    assert loaded_job(tmp_path, "routine").max_attempts_per_target == 3


def warnings_with(tmp_path: Path, text: str) -> list[str]:
    """The warnings of `validate` holding `text`, for the job `load` wrote."""
    config = load_config_dir(tmp_path / "jobs.d")
    findings = check_config(config, systemd_unit=tmp_path / "no.service")
    return [
        finding.message
        for finding in findings
        if finding.severity == "warning" and text in finding.message
    ]


def unread_warnings(tmp_path: Path) -> list[str]:
    """What `validate` says about keys a job file sets and nothing reads."""
    return warnings_with(tmp_path, "sets '")


@pytest.mark.filterwarnings("ignore:Loading config from a single file")
def test_the_shipped_job_files_set_no_key_that_nothing_reads() -> None:
    jobs = (
        *load_config_dir(DEPLOY / "jobs.d").jobs,
        *load_config(DEPLOY / "jobs.example.yaml").jobs,
    )

    assert {job.name: job.ignored_keys for job in jobs if job.ignored_keys} == {}


def fallback_warnings(tmp_path: Path) -> list[str]:
    return warnings_with(tmp_path, "fallback_model")


@pytest.mark.parametrize(
    ("kind", "key", "value"),
    [
        ("routine", "max_findings_per_dispatch", 3),
        ("gated", "ledger_retention_days", 30),
        ("pipeline", "adopt_baseline", False),
        ("routine", "fix_prompt", "fix it"),
        ("routine", "prompt_file", "prompt.md"),
        # Live job files keep it from when it was required (issue 123).
        ("pipeline", "prompt_file", "prompt.md"),
        ("gated", "deadline_ms", 1000),
        ("routine", "target", "base"),
        ("routine", "max_workers_per_tick", 2),
        ("gated", "max_targets_per_run", 1),
        ("pipeline", "max_attempts_per_target", 2),
        ("pipeline", "prompt", "do it"),
        ("pipeline", "timeout_ms", 1000),
        ("pipeline", "start_timeout_ms", 1000),
        ("pipeline", "agent_kind", "claude"),
        ("pipeline", "model", "sonnet"),
        # The kind is named as the file spells it, though the job loads as a routine.
        ("review", "base", "develop"),
        ("review", "deadline_ms", 5),
    ],
)
def test_validate_warns_about_a_key_the_jobs_kind_does_not_read(
    tmp_path: Path, kind: str, key: str, value: object
) -> None:
    loaded_job(tmp_path, kind, {key: value})

    assert unread_warnings(tmp_path) == [
        f"nightly: sets '{key}' but kind {kind} does not read it"
    ]


@pytest.mark.parametrize("kind", MINIMAL)
def test_validate_is_silent_about_keys_the_kind_reads(
    tmp_path: Path, kind: str
) -> None:
    loaded_job(tmp_path, kind)

    assert unread_warnings(tmp_path) == []


@pytest.mark.parametrize(
    ("kind", "key", "value"),
    [
        ("gated", "pick", None),
        ("pipeline", "verify", []),
        ("routine", "fix_prompt", ""),
        ("routine", "deadline_ms", None),
        # `kind: review` spells its cap this way, and only a PR target is accepted.
        ("review", "max_workers_per_tick", 2),
        ("review", "target", "pr"),
    ],
)
def test_validate_is_silent_about_an_empty_value_and_what_review_reads(
    tmp_path: Path, kind: str, key: str, value: object
) -> None:
    loaded_job(tmp_path, kind, {key: value})

    assert unread_warnings(tmp_path) == []


def test_validate_is_silent_about_an_inherited_key_the_kind_does_not_read(
    tmp_path: Path,
) -> None:
    loaded_job(
        tmp_path,
        "pipeline",
        defaults={"timeout_ms": 1000, "start_timeout_ms": 1000},
    )

    assert unread_warnings(tmp_path) == []


@pytest.mark.parametrize(
    ("kind", "extra", "message"),
    [
        (
            "gated",
            {"checks": [{"command": "make"}], "max_workers_per_tick": 2},
            (
                "sets 'max_workers_per_tick' but a gated job with a base target does not "
                "read it"
            ),
        ),
        (
            "routine",
            {"max_attempts_per_target": 2},
            (
                "sets 'max_attempts_per_target' but a routine job without a multi-target "
                "pick does not read it"
            ),
        ),
        (
            "routine",
            {"pick": "oldest_unreviewed_pr", "max_attempts_per_target": 2},
            (
                "sets 'max_attempts_per_target' but a routine job without a multi-target "
                "pick does not read it"
            ),
        ),
        (
            "routine",
            {"tmp_hygiene": {"enabled": False}},
            "sets 'tmp_hygiene' but only the value in defaults is read",
        ),
        (
            "gated",
            {"checks": [EVENT_CHECK], "retry_attempts": 2},
            (
                "sets 'retry_attempts' but a gated job with a github_event check does "
                "not read it"
            ),
        ),
        (
            # An event is tried again whatever this says, so 0 is not what happens.
            "gated",
            {"checks": [EVENT_CHECK], "retry_attempts": 0},
            (
                "sets 'retry_attempts' but a gated job with a github_event check does "
                "not read it"
            ),
        ),
        (
            "gated",
            {"checks": [EVENT_CHECK], "retry_on": ["clone_failed"]},
            "sets 'retry_on' but a gated job with a github_event check does not read it",
        ),
        (
            "gated",
            {"checks": [EVENT_CHECK], "on_missed": "notify"},
            "sets 'on_missed' but a gated job with a github_event check does not read it",
        ),
        (
            "gated",
            {"checks": [EVENT_CHECK, {"github_event": {"query": "ci:failed"}}]},
            "sets 'checks' to more than one github_event but only the first is polled",
        ),
        (
            "routine",
            {"trigger": {"event": EVENT_CHECK}, "on_missed": "notify"},
            "sets 'on_missed' but a job without a cron does not read it",
        ),
        (
            "routine",
            {"trigger": {"request": True}, "catch_up_minutes": 30},
            "sets 'catch_up_minutes' but a job without a cron does not read it",
        ),
        (
            "routine",
            {"trigger": {"request": True}, "retry_attempts": 2},
            (
                "sets 'retry_attempts' but a job that only starts on request does not "
                "read it"
            ),
        ),
    ],
    ids=[
        "base_gate_workers",
        "single_run",
        "single_target_pick",
        "tmp_hygiene",
        "event_gate_retries",
        "event_gate_no_retries",
        "event_gate_retry_reasons",
        "event_gate_missed",
        "second_event",
        "event_trigger_missed",
        "request_catch_up",
        "request_retries",
    ],
)
def test_validate_names_why_this_job_does_not_read_a_key(
    tmp_path: Path, kind: str, extra: dict[str, object], message: str
) -> None:
    loaded_job(tmp_path, kind, extra)

    assert unread_warnings(tmp_path) == [f"nightly: {message}"]


@pytest.mark.parametrize(
    ("kind", "extra"),
    [
        ("routine", {"pick": "my_open_prs", "select": ["author"]}),
        ("review", {}),
        ("gated", {}),
    ],
    ids=["my_open_prs", "review", "pr_gate"],
)
def test_validate_is_silent_where_the_shape_reads_the_key(
    tmp_path: Path, kind: str, extra: dict[str, object]
) -> None:
    loaded_job(tmp_path, kind, {**extra, "max_attempts_per_target": 2})

    assert unread_warnings(tmp_path) == []


@pytest.mark.parametrize(
    ("kind", "extra"),
    [
        ("routine", {"trigger": {"request": True}, "retry_attempts": 0}),
        ("routine", {"trigger": {"event": EVENT_CHECK}, "retry_attempts": 2}),
        (
            "gated",
            {
                "trigger": {"cron": CRON, "event": EVENT_CHECK},
                "retry_attempts": 2,
                "on_missed": "notify",
                "catch_up_minutes": 30,
            },
        ),
    ],
    ids=[
        "request_without_retries",
        "event_trigger",
        "event_trigger_beside_a_cron",
    ],
)
def test_validate_is_silent_where_the_trigger_reads_the_key(
    tmp_path: Path, kind: str, extra: dict[str, object]
) -> None:
    loaded_job(tmp_path, kind, extra)

    assert unread_warnings(tmp_path) == []


# The job of each case, and whether it ever starts a second agent on `fallback_model`.
FALLBACK_CASES: dict[str, tuple[str, dict[str, object], bool]] = {
    "gated": ("gated", {}, True),
    "audit": ("audit", {}, True),
    "routine": ("routine", {}, True),
    "my_open_prs": ("routine", {"pick": "my_open_prs", "select": ["author"]}, False),
    "review": ("review", {}, False),
    "pipeline": ("pipeline", {}, False),
}


@pytest.mark.parametrize("where", ["job_file", "defaults"])
@pytest.mark.parametrize("case", FALLBACK_CASES)
def test_validate_says_at_most_once_that_a_fallback_model_is_not_used(
    tmp_path: Path, case: str, where: str
) -> None:
    kind, extra, uses_it = FALLBACK_CASES[case]
    fallback: dict[str, object] = {"fallback_model": "sonnet"}
    if where == "job_file":
        loaded_job(tmp_path, kind, {**extra, **fallback})
    else:
        loaded_job(tmp_path, kind, extra, defaults=fallback)

    assert len(fallback_warnings(tmp_path)) == (0 if uses_it else 1)


@pytest.mark.parametrize("case", FALLBACK_CASES)
def test_an_inherited_fallback_model_the_agent_kind_cannot_select_is_said_once(
    tmp_path: Path, case: str
) -> None:
    kind, extra, _uses_it = FALLBACK_CASES[case]
    loaded_job(
        tmp_path,
        kind,
        extra,
        defaults={"fallback_model": "sonnet", "agent_kind": "cursor"},
    )

    assert fallback_warnings(tmp_path) == [
        (
            "nightly: inherits fallback_model from defaults but agent_kind cursor has no "
            "model selection (issue 109)"
        )
    ]
