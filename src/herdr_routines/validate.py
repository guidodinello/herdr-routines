"""The rules of `validate`: what is wrong with a loaded config on this host."""

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, assert_never

from herdr_routines.config import (
    MULTI_TARGET_SELECTORS,
    IgnoredKey,
    Job,
    RoutinesConfig,
)
from herdr_routines.issue_refinement import job_is_opencode_only
from herdr_routines.repos import is_repo_less
from herdr_routines.schedule import ever_fires, tick_budget_ms

# `history_max_bytes` under this would rotate on essentially every tick (a 5-minute tick
# appending a handful of lines per run crosses 1 MiB in well under a day). A soft
# `validate` warning, not a load error — same posture as the $ROUTINE_REPORT checks.
TINY_HISTORY_MAX_BYTES = 1_048_576  # 1 MiB

# Margin added on top of the largest job's timeout_ms when checking the systemd service unit's
# TimeoutStartSec — see docs/plan-v1.md §3 on why TimeoutStartSec must never be `infinity`.
SYSTEMD_TIMEOUT_MARGIN_SECONDS = 300

_TIMEOUT_START_SEC_RE = re.compile(
    r"^TimeoutStartSec=(?P<value>\S.*?)\s*$", re.MULTILINE
)

# systemd.time(7) unit suffixes, in seconds. A bare number with no suffix means seconds.
_SYSTEMD_TIME_UNIT_SECONDS = {
    "us": 0.000001,
    "usec": 0.000001,
    "ms": 0.001,
    "msec": 0.001,
    "s": 1.0,
    "sec": 1.0,
    "secs": 1.0,
    "second": 1.0,
    "seconds": 1.0,
    "m": 60.0,
    "min": 60.0,
    "mins": 60.0,
    "minute": 60.0,
    "minutes": 60.0,
    "h": 3600.0,
    "hr": 3600.0,
    "hrs": 3600.0,
    "hour": 3600.0,
    "hours": 3600.0,
    "d": 86400.0,
    "day": 86400.0,
    "days": 86400.0,
    "w": 604800.0,
    "week": 604800.0,
    "weeks": 604800.0,
}

_TIME_SPAN_TOKEN_RE = re.compile(r"(\d+(?:\.\d+)?)\s*([a-zA-Z]*)")


def _why_fallback_is_unused(job: Job) -> str | None:
    """Why a set `fallback_model` can never start a second agent for `job`, or None."""
    if job.kind == "pipeline":
        return "kind pipeline picks each stage's models itself"
    if job.pick in MULTI_TARGET_SELECTORS:
        return f"pick {job.pick} gives each target one attempt"
    if job.fallback_model == job.model:
        return "it is the job's own model"
    if job.failure_markers == ():
        return "failure_markers is empty, so no quota wall is ever seen"
    return None


def _parse_systemd_seconds(value: str) -> float | None:
    """Parse a systemd.time(7) span (e.g. "3000", "50min", "1h 30min") into seconds, or None
    if it doesn't match the grammar we support."""
    value = value.strip()
    if re.fullmatch(r"\d+", value):
        return float(value)

    total = 0.0
    pos = 0
    matched_any = False
    for m in _TIME_SPAN_TOKEN_RE.finditer(value):
        if m.start() != pos:
            return None
        number, unit = m.groups()
        unit = unit.lower()
        if unit not in _SYSTEMD_TIME_UNIT_SECONDS:
            return None
        total += float(number) * _SYSTEMD_TIME_UNIT_SECONDS[unit]
        matched_any = True
        pos = m.end()
    if not matched_any or pos != len(value):
        return None
    return total


@dataclass(frozen=True, slots=True)
class ConfigFinding:
    """One thing `validate` says. An `error` makes the command fail; a `warning` does not."""

    severity: Literal["error", "warning"]
    message: str


# What an inherited key's kind does with it, per key that can be inherited and dropped.
_NOT_HONORED = {
    "pick": "does not honor it (issue 073)",
    "verify": "does not honor it yet (issue 071 phase A)",
}


def _ignored_key_warning(job: Job, ignored: IgnoredKey) -> str:
    name, key, kind = job.name, ignored.key, ignored.kind
    match ignored.because:
        case "kind_drops_inherited":
            return f"{name}: inherits {key} from defaults but kind {kind} {_NOT_HONORED[key]}"
        case "agent_kind_drops_inherited":
            return (
                f"{name}: inherits {key} from defaults but agent_kind "
                f"{job.agent_kind} has no model selection (issue 109)"
            )
        case "kind_does_not_read":
            return f"{name}: sets '{key}' but kind {kind} does not read it"
        case "only_defaults_are_read":
            return f"{name}: sets '{key}' but only the value in defaults is read"
        case "base_target_does_not_read":
            return (
                f"{name}: sets '{key}' but a {kind} job with a base target does not "
                "read it"
            )
        case "single_target_does_not_read":
            return (
                f"{name}: sets '{key}' but a {kind} job without a multi-target pick "
                "does not read it"
            )
        case "event_check_does_not_read":
            return (
                f"{name}: sets '{key}' but a {kind} job with a github_event check does "
                "not read it"
            )
        case "only_first_event_is_polled":
            return (
                f"{name}: sets '{key}' to more than one github_event but only the "
                "first is polled"
            )
        case "cronless_does_not_read":
            return f"{name}: sets '{key}' but a job without a cron does not read it"
        case "request_only_does_not_read":
            return (
                f"{name}: sets '{key}' but a job that only starts on request does not "
                "read it"
            )
        case _:
            assert_never(ignored.because)


def check_config(config: RoutinesConfig, *, systemd_unit: Path) -> list[ConfigFinding]:
    """Every problem of a loaded config on this host, in the order `validate` prints them:
    warnings, then errors, with the loader's own errors first among the errors.

    Reads the disk (checkouts, the unit), never the network. A unit that does
    not exist is skipped, since `validate` also runs before deployment. Never raises for a
    job that `config_file` loaded."""
    problems: list[str] = []
    warnings: list[str] = []

    # Per-file errors from directory loader (jobs.d/ layout).
    problems.extend(config.errors)

    for job in config.jobs:
        # Triggers (issue 075): a job that nothing fires, or one `/job` can never reach.
        if job.cron is None and job.trigger_event is None and not job.request:
            warnings.append(
                f"{job.name}: no trigger (cron, event or request): it never runs on "
                "its own; only `herdr-routines run` reaches it"
            )
        if job.request and not job.enabled:
            warnings.append(
                f"{job.name}: request: true but enabled: false: /job refuses it, so "
                "it can never run"
            )
        # Not in the loader: a job file with a load error stops the whole tick, and this cron
        # only leaves its own job never due (issue 135).
        if job.cron is not None and not ever_fires(job.cron):
            problems.append(
                f"{job.name}: cron {job.cron!r} never fires: no date matches it"
            )
        if is_repo_less(job):
            # kind: review has no single checkout: `repo` is the managed base dir, and
            # per-repo checkouts are created lazily at tick time. Nothing on disk to
            # validate here.
            pass
        elif job.repository is not None:
            # Repository jobs: skip existence/.git errors, warn if not yet cloned
            if not job.repo.exists():
                warnings.append(
                    f"{job.name}: repository job not yet cloned: {job.repo}"
                )
        else:
            if not job.repo.exists():
                problems.append(f"{job.name}: repo path does not exist: {job.repo}")
            elif (job.workspace == "worktree" or job.kind == "pipeline") and not (
                job.repo / ".git"
            ).exists():
                # `workspace: worktree` calls `herdr worktree create --cwd <repo>`, which creates a
                # *new* linked worktree elsewhere (under ~/.herdr/worktrees/) from whatever `repo`
                # is — confirmed empirically against a live herdr server: a plain clone (`.git` a
                # directory) works exactly like an already-linked worktree (`.git` a file) here.
                # `repo` just needs to be a git repo at all, either shape. `workspace:` doesn't
                # apply to kind: pipeline (config_file rejects it explicitly), but its `repo` is
                # still always the plain parent clone the orchestrator branches its own worktree
                # from — checked the same way regardless of the (unused, possibly
                # defaults.yaml-inherited) `job.workspace` value.
                problems.append(
                    f"{job.name}: repo is not a git repository (no .git): {job.repo}"
                )
        if (
            job.enabled
            # gated and audit jobs inject their own prompts when `prompt` is empty; an
            # audit's verdict is its manifest, not $ROUTINE_REPORT. A pipeline has no prompt
            # of its own, only its stages do. (A `kind: review` job loads with the engine
            # review prompt, which does name it.)
            and job.kind not in ("gated", "audit", "pipeline")
            and (job.prompt is None or "$ROUTINE_REPORT" not in job.prompt)
        ):
            # A run only settles as "done" when the report file exists and is non-empty (see
            # runner.execute_run's no_report check); the agent only writes it if the prompt
            # asks. A prompt that never mentions the placeholder can never succeed. Empty
            # prompts are diagnosed separately — they fail earlier as agent_prompt_failed
            # (config_file defaults an omitted prompt to ""), not no_report.
            if job.prompt is None or not job.prompt.strip():
                warnings.append(
                    f"{job.name}: prompt is empty — the run will fail before "
                    f"$ROUTINE_REPORT can be written; set a prompt that tells the "
                    f"agent to write its summary there"
                )
            else:
                warnings.append(
                    f"{job.name}: prompt never mentions $ROUTINE_REPORT — the run will always "
                    f"fail with no_report; tell the agent to write its summary there"
                )

    # A key that does nothing would otherwise be dropped without a word; and a prompt that
    # runs /code-review with no `review_posted` gate is done on the agent's word, the #839
    # incident.
    for job in config.jobs:
        for ignored in job.ignored_keys:
            warnings.append(_ignored_key_warning(job, ignored))
        if job.fallback_model and (why := _why_fallback_is_unused(job)):
            warnings.append(
                f"{job.name}: fallback_model is never used: {why} (issue 109)"
            )
        if (
            job.enabled
            and job.kind == "routine"
            and job.prompt is not None
            and "/code-review" in job.prompt
            and "review_posted" not in job.verify
        ):
            warnings.append(
                f"{job.name}: prompt runs /code-review but verify lacks review_posted — "
                f"the run is done on the agent's word (issue 071)"
            )

    # Issue 029: the issue-refinement job is opencode only, no Claude. Keyed on the
    # prompt running the refinement selector rather than on the job name, so a
    # renamed or copied refinement job is still covered. Soft, like the checks above.
    for job in config.jobs:
        if (
            job.enabled
            and job.prompt is not None
            and "herdr-routines refine-issue" in job.prompt
            and not job_is_opencode_only(
                {
                    "agent_kind": job.agent_kind,
                    "model": job.model,
                    "fallback_model": job.fallback_model,
                }
            )
        ):
            warnings.append(
                f"{job.name}: runs `herdr-routines refine-issue` but is not opencode-only "
                f"(agent_kind={job.agent_kind}, model={job.model}, "
                f"fallback_model={job.fallback_model}) — issue 029 keeps the "
                f"issue-refinement job off Claude"
            )

    # Soft, exit-code-unchanged, same posture as the $ROUTINE_REPORT checks above: a
    # threshold this small is almost certainly a typo or a test, but rotation is
    # non-destructive (it renames, never deletes) so a bad value costs file churn, not data.
    if (
        config.retention.history_max_bytes is not None
        and config.retention.history_max_bytes < TINY_HISTORY_MAX_BYTES
    ):
        warnings.append(
            f"retention.history_max_bytes is {config.retention.history_max_bytes} bytes, "
            f"below 1 MiB — history.jsonl will roll on essentially every tick; "
            f"expect a new history-<timestamp>.jsonl per tick"
        )

    unit_finding = _check_systemd_timeout(config, systemd_unit)
    if unit_finding is not None:
        found = warnings if unit_finding.severity == "warning" else problems
        found.append(unit_finding.message)

    return [
        *(ConfigFinding("warning", message) for message in warnings),
        *(ConfigFinding("error", message) for message in problems),
    ]


def _check_systemd_timeout(
    config: RoutinesConfig, unit_path: Path
) -> ConfigFinding | None:
    """If the systemd service unit exists, make sure its TimeoutStartSec covers a tick running
    every enabled job sequentially in the worst case — a unit with too small a value (or the
    tempting `infinity`) can leave a wedged tick blocking every future run forever. Silently
    skipped if the unit file isn't found, since `validate` is also usable before deployment
    exists. A unit that covers that but not every agent start of a PR gate is a warning."""
    enabled_jobs = [job for job in config.jobs if job.enabled]
    if not enabled_jobs or not unit_path.exists():
        return None

    directive_lines = [
        line
        for line in unit_path.read_text().splitlines()
        if not line.lstrip().startswith("#")
    ]
    text = "\n".join(directive_lines)

    if re.search(r"^TimeoutStartSec=infinity\s*$", text, re.MULTILINE):
        return ConfigFinding(
            "error",
            f"{unit_path}: TimeoutStartSec=infinity is a trap — see docs/plan-v1.md §3",
        )

    match = _TIMEOUT_START_SEC_RE.search(text)
    if match is None:
        return ConfigFinding("error", f"{unit_path}: no TimeoutStartSec= line found")

    unit_timeout_s = _parse_systemd_seconds(match.group("value"))
    if unit_timeout_s is None:
        return ConfigFinding(
            "error",
            f"{unit_path}: could not parse TimeoutStartSec={match.group('value')!r}",
        )

    # A tick runs every due job sequentially in one service invocation, so the worst case is
    # every enabled job being due at once.
    total_job_seconds = sum(tick_budget_ms(job) for job in enabled_jobs) / 1000
    required_s = total_job_seconds + SYSTEMD_TIMEOUT_MARGIN_SECONDS
    if unit_timeout_s < required_s:
        message = (
            f"{unit_path}: TimeoutStartSec={unit_timeout_s:.0f} is less than the sum of every "
            f"enabled job's start+run timeout ({total_job_seconds:.0f}s, worst case for one "
            f"tick) plus {SYSTEMD_TIMEOUT_MARGIN_SECONDS}s margin = {required_s:.0f}s — bump it"
        )
        return ConfigFinding("error", message)

    # `tick_budget_ms` counts one agent start for a gated job, and a PR gate starts one per
    # worker. Only warned about: requiring it would fail configs that pass today.
    later_starts_s = (
        sum(
            (job.max_workers_per_tick - 1) * job.start_timeout_ms
            for job in enabled_jobs
            if job.kind == "gated" and job.target == "pr"
        )
        / 1000
    )
    if unit_timeout_s < required_s + later_starts_s:
        return ConfigFinding(
            "warning",
            f"{unit_path}: TimeoutStartSec={unit_timeout_s:.0f} covers one agent start for "
            "each PR gate job, not one per worker: with every start a tick may need "
            f"{required_s + later_starts_s:.0f}s — bump it",
        )
    return None
