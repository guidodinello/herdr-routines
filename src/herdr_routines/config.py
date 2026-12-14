"""Config loading and validation: YAML -> Job dataclasses.

Pure: no filesystem access beyond reading YAML files, no subprocess, no clock reads
(the caller supplies `now` where it matters). This is what makes it fully unit-testable.

Supports two config layouts:
- Legacy single file: ``jobs.yaml`` (deprecated, emits a warning when used).
- Directory layout: ``jobs.d/`` with one ``<name>.yaml`` per job, an optional
  ``defaults.yaml`` for shared fields, an optional ``retention.yaml`` for the
  state-dir retention policy (issue 021), and optional ``telegram_spawn.yaml`` /
  ``trusted_review_authors.yaml`` twins of those top-level blocks.  The loader picks
  directory over file when both exist.
"""

import os
import re
import warnings
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final, Literal, NamedTuple, TypedDict, TypeGuard, get_args
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml
from croniter import croniter
from logger import get_logger

log = get_logger(__name__)

# Kinds documented by `herdr agent` --help on herdr 0.8.2 (see docs/plan-v1.md).
VALID_AGENT_KINDS = frozenset(
    {
        "pi",
        "claude",
        "codex",
        "gemini",
        "cursor",
        "devin",
        "agy",
        "cline",
        "omp",
        "mastracode",
        "opencode",
        "copilot",
        "kimi",
        "kiro",
        "droid",
        "amp",
        "grok",
        "hermes",
        "kilo",
        "qodercli",
        "qwen",
        "maki",
    }
)

# Native model-selection flag per agent kind, passed as a native arg after `--`. Confirmed
# empirically against herdr 0.8.2 (see docs/plan-v1.md): only these kinds have a pinned-down
# flag. Consumed by herdr.py's `build_agent_start_args`, which is where the flag is applied.
# codex 0.52.0 --help: --model <model> (confirmed 2026-09-14)
# opencode is deliberately absent: opencode 2's TUI has no model flag (`-m` is rejected), so
# `HerdrClient.agent_start` picks its model through the server API instead (see
# `MODEL_SELECTABLE_KINDS`).
AGENT_MODEL_FLAGS: dict[str, str] = {
    "claude": "--model",
    "codex": "--model",
}

# Agent kinds a job's `model` is accepted for: the native-flag kinds plus opencode, whose model
# is set on the session (`opencode api session.create` / `session.switchModel`, then
# `agent start -- -s <session>`), verified live on opencode 2.4.1 (2026-11-24).
OPENCODE_KIND = "opencode"
MODEL_SELECTABLE_KINDS: frozenset[str] = frozenset(AGENT_MODEL_FLAGS) | {OPENCODE_KIND}


def split_provider_model(model: str) -> tuple[str, str]:
    """`provider/model` -> `(provider, model)`, split at the FIRST `/` only: openrouter ids
    carry more (`openrouter/nvidia/nemotron-...:free`). A bare id raises ValueError: opencode 1
    tolerated `-m big-pickle` because the global default happened to match, but a session is
    created for an explicit provider."""
    provider, sep, model_id = model.partition("/")
    if not sep or not provider or not model_id:
        raise ValueError(
            f"opencode model {model!r} must be 'provider/model' (e.g. opencode/big-pickle)"
        )
    return provider, model_id


def _check_model_form(model: str, agent_kind: object) -> str | None:
    """The reason an opencode `model` is malformed, else None. Other kinds pass through."""
    if agent_kind != OPENCODE_KIND:
        return None
    try:
        split_provider_model(model)
    except ValueError as e:
        return str(e)
    return None


WorkspaceMode = Literal["worktree", "root"]
VALID_WORKSPACE_MODES: frozenset[WorkspaceMode] = frozenset(get_args(WorkspaceMode))
OnMissed = Literal["log", "notify"]
VALID_ON_MISSED: frozenset[OnMissed] = frozenset(get_args(OnMissed))

# Per-job notification policy (issue 009). Governs the terminal-state `_notify()` calls
# in tick.py — not `on_missed`, which is its own pre-existing opt-in and stays orthogonal
# (see tick.py's `_notify_gate` docstring for the full four-tier semantics). "terminal"
# is the default: it reproduces pre-issue-009 behavior exactly (one notification per
# run's terminal outcome — done or failed — never a mid-run progress ping), which is
# what "defaulting to a single terminal-state notification" in the issue's acceptance
# criteria requires. "always" > "terminal" > "on-finding" > "on-failure" is a strict
# hierarchy, each a subset of the last.
NotifyPolicy = Literal["always", "terminal", "on-finding", "on-failure"]
VALID_NOTIFY_POLICIES: frozenset[NotifyPolicy] = frozenset(get_args(NotifyPolicy))

# Single dispatch key (issue 049). "routine" (default) = plain unconditional execute_run;
# "gated" = gate checks + fix dispatch (_process_gated_job); "pipeline" = detached
# systemd-run launch (_process_pipeline_job); "audit" = report-diff gate job (issue 057):
# schedule an audit skill, parse its findings manifest, diff against the ledger, and
# dispatch fixes only for new/regressed findings. Gate mode is no longer an orthogonal axis:
# (the old `checks is not None` discriminator); kind is the exhaustive SSOT.
JobKind = Literal["routine", "gated", "pipeline", "audit"]
VALID_JOB_KINDS: frozenset[JobKind] = frozenset(get_args(JobKind))

# `kind: review` (issue 055) is accepted in a job file as config sugar (issue 076): it loads
# as a `kind: routine` job with `pick: my_open_prs`, `verify: [review_posted]`, the engine
# review prompt and `max_targets_per_run = max_workers_per_tick`, so no `Job` ever has it.
REVIEW_SUGAR_KIND = "review"
ACCEPTED_KIND_VALUES = VALID_JOB_KINDS | {REVIEW_SUGAR_KIND}

# Post-run verify gates a job can list under `verify:` (issue 071). The registry of gate
# functions lives in verify.py, which imports Job from here, so the closed name set is
# defined here and a test pins the two to the same keys.
VerifyGate = Literal[
    "review_posted",
    "report_wellformed",
    "worktree_clean",
    "pushed_or_replied",
    "commented_or_linked",
]
VALID_VERIFY_GATES: frozenset[VerifyGate] = frozenset(get_args(VerifyGate))
# Gates the gated fix-worker path (issues 070, 078) always runs itself. They need a
# worktree, a dispatch-time head, the threads the worker was given, or a gh probe of the
# event's issue, none of which `execute_run` has, so a job cannot list them under
# `verify:`.
FIX_WORKER_VERIFY_GATES: frozenset[VerifyGate] = frozenset(
    {"worktree_clean", "pushed_or_replied", "commented_or_linked"}
)

# Target selectors a routine job can name under `pick:` (issue 073): code chooses what the
# run acts on before any agent starts. Same arrangement as the verify gates: the registry
# lives in target_selectors.py (which imports Job), the closed name set lives here. The key
# is `pick`, not `selector`, so it cannot be misread as `kind: review`'s `select:` list or
# the gated kind's `target: pr|base`.
TargetSelector = Literal["oldest_unreviewed_pr", "my_open_prs"]
VALID_TARGET_SELECTORS: frozenset[TargetSelector] = frozenset(get_args(TargetSelector))
# The selectors that may return several targets (issue 076). Only they accept
# `max_targets_per_run` above 1, and `select:` / `include_auto_branches:` configure them.
MULTI_TARGET_SELECTORS: frozenset[TargetSelector] = frozenset({"my_open_prs"})

# Recognized values for a `my_open_prs` job's `select` list (issues 055, 076). "author" is the
# default-worthy one; "review_requested" is opt-in because it puts the routine in someone
# else's PR queue.
ReviewSelectMode = Literal["author", "review_requested"]
VALID_REVIEW_SELECT: frozenset[str] = frozenset(get_args(ReviewSelectMode))

# Closed set of known terminal RunOutcome.reason values eligible for retry.
# Derived from runner.py + tick.py failure sites. Unknown strings in retry_on
# raise ConfigError to catch typos and drift as new reasons are added.
VALID_RETRY_REASONS = frozenset(
    {
        "agent_start_failed",
        "agent_not_interactive",
        "pane_creation_failed",
        "clone_failed",
        "repo_sync_failed",
        "agent_prompt_failed",
        "tmp_full",
        "report_dir_creation_failed",
        "blocked",
        "no_report",
        "quota_exhausted",
        # Note: `interrupted_unknown` and `unsettled_status_unknown` are excluded —
        # they are emitted with state="interrupted_unknown", not "failed", so a
        # tick-scheduled retry (which requires a `failed` record) cannot match them.
    }
)

# The safe default whitelist: every reason produced before an agent starts. An agent that
# already ran could have side effects (a review posted, a PR pushed), so post-agent reasons
# are opt-in only. Sorted at the point of use for a stable config value.
PRE_AGENT_RETRY_REASONS = frozenset(
    {
        "clone_failed",
        "repo_sync_failed",
        "pane_creation_failed",
        "agent_start_failed",
        "report_dir_creation_failed",
    }
)
# Retries happen on later ticks, so one extra attempt is a low-cost default.
DEFAULT_RETRY_ATTEMPTS = 1

# A pipeline job's fixed catch_up_minutes. NOT 0: `schedule.decide()`'s grace window is a
# strict `late <= grace`, and tick only samples every 5 minutes and evaluates jobs
# sequentially under one lock — a job listed after a slow gated job (e.g. babysit-prs
# dispatching PR-fix workers) can easily be evaluated 30-60+ minutes after its cron
# instant on an ordinary night. `catch_up_minutes: 0` would then report MISSED on
# essentially every run, not just genuine multi-hour outages (confirmed empirically:
# test_schedule.py's own test_catch_up_zero_means_no_backfill_at_all shows even 30s late
# with grace 0 -> MISSED). This value only needs to comfortably exceed realistic
# same-night tick delay while staying far short of "into the workday" — see the issue's
# log for the incident this corrects (an earlier revision required exactly 0, audited but
# never run against a real multi-job tick).
PIPELINE_CATCH_UP_MINUTES = 60

# Job name feeds the live agent name as f"rt-{name}", and Herdr caps agent names at 32 chars
# matching [a-z][a-z0-9_-]{0,31}. "rt-" costs 3, so the job name gets 24.
NAME_RE = re.compile(r"^[a-z][a-z0-9_-]{0,23}$")

_DEFAULTS_ALLOWED_KEYS = frozenset(
    {
        "agent_kind",
        "workspace",
        "timeout_ms",
        "start_timeout_ms",
        "catch_up_minutes",
        "timezone",
        "on_missed",
        "failure_markers",
        "fallback_model",
        "tmp_hygiene",
        "notify_policy",
        "verify",
        "pick",
    }
)

_JOB_REQUIRED_KEYS = frozenset({"name"})
_RETENTION_ALLOWED_KEYS = frozenset(
    {"history_max_bytes", "history_max_age_days", "reports_max_age_days"}
)
# Recognized non-job files in a jobs.d/ directory. `defaults.yaml` was already special-cased
# in load_config_dir; `retention.yaml` is its issue-021 twin (the directory-layout spelling
# of the top-level `retention:` block).
_RETENTION_FILENAME = "retention.yaml"
# The directory-layout spelling of the top-level `telegram_spawn:` block (issue 024).
# Recognized as a non-job file, like the two above, so it is never loaded as a job.
_TELEGRAM_SPAWN_FILENAME = "telegram_spawn.yaml"
# The directory-layout spelling of the top-level `trusted_review_authors:` list. Its
# document is the bare list itself, the same "file = the block's value" shape as above.
_TRUSTED_REVIEW_AUTHORS_FILENAME = "trusted_review_authors.yaml"
_NON_JOB_FILENAMES = frozenset(
    {
        "defaults.yaml",
        _RETENTION_FILENAME,
        _TELEGRAM_SPAWN_FILENAME,
        _TRUSTED_REVIEW_AUTHORS_FILENAME,
    }
)
# Recognized keys under `telegram_spawn:` / an alias record (issue 024). Anything else is a
# typo and rejected, same posture as `retention:` and `defaults:`.
_TELEGRAM_SPAWN_ALLOWED_KEYS = frozenset({"allowed_chat_id", "aliases"})
_SPAWN_ALIAS_ALLOWED_KEYS = frozenset(
    {"alias", "repo", "agent_kind", "workspace", "base", "model"}
)
# A Bot API chat id is positive only for a private 1:1 chat with a user; basic groups are
# negative and supergroups/channels are negative with a 1000000000000 offset (the "-100"
# prefix) — https://core.telegram.org/api/bots/ids. The id is the only identity the
# spawn bridge passes in, so it can only tell "one known person" apart from "everyone
# in some group" when the allowlisted chat is a private one.
_PRIVATE_CHAT_ID_RE = re.compile(r"[1-9][0-9]*")


def is_private_chat_id(chat_id: int | str) -> bool:
    """Whether ``chat_id`` is a Telegram private (1:1 user) chat id: a positive decimal
    integer. Group, supergroup and channel ids are negative, so they never pass."""
    return _PRIVATE_CHAT_ID_RE.fullmatch(str(chat_id).strip()) is not None


_JOB_ALLOWED_KEYS = (
    _JOB_REQUIRED_KEYS
    | _DEFAULTS_ALLOWED_KEYS
    | frozenset(
        {
            "enabled",
            "base",
            "model",
            "prompt",
            "checks",
            "target",
            "max_workers_per_tick",
            "max_targets_per_run",
            "max_attempts_per_target",
            "repo",
            "repository",
            "kind",
            "prompt_file",
            "deadline_ms",
            "tmp_hygiene",
            "retry_attempts",
            "retry_on",
            # kind: audit (issue 057). Deliberately NOT in _DEFAULTS_ALLOWED_KEYS:
            # an audit's identity (which skill/command) and its budget are per-job.
            "audit",
            "max_findings_per_dispatch",
            "ledger_retention_days",
            "adopt_baseline",
            "fix_prompt",
            # `pick: my_open_prs` / kind: review (issues 055, 076). Deliberately NOT in
            # _DEFAULTS_ALLOWED_KEYS: what a review job watches is per-job identity, not a
            # shared default.
            "select",
            "include_auto_branches",
            # Labels that make `pick: oldest_unreviewed_pr` skip a PR (issue 101).
            # Deliberately NOT in _DEFAULTS_ALLOWED_KEYS: which labels are exempt is that
            # job's identity, and the key only makes sense with one specific pick.
            "pick_skip_labels",
            # Triggers (issue 075): `cron:` is shorthand for `trigger: {cron: ...}`. Exactly
            # one of the two is required (`_build_trigger`); neither is a defaults key.
            "cron",
            "trigger",
        }
    )
)

JobTarget = Literal["pr", "base"]
VALID_TARGETS: frozenset[JobTarget] = frozenset(get_args(JobTarget))

# Closed set of `github_event` query strings (issue 014, spec v2 §1). A poll-based
# event predicate, not freeform GH search: the accepted shapes are what the poll
# function knows how to diff deterministically.
VALID_GITHUB_EVENT_QUERIES = frozenset({"prs:labels", "issues:opened", "ci:failed"})

# Allowed keys inside a `github_event.match` mapping. Deliberately tiny for v1: the
# powerset of matchable payload fields grows with the query set, and there are no real
# callers beyond the labelled-PR case yet. Closing it here keeps config pure.
VALID_GITHUB_EVENT_MATCH_KEYS = frozenset({"label", "branch", "author"})

_JOB_DEFAULTS = {
    "enabled": True,
    "agent_kind": "claude",
    "workspace": "worktree",
    "base": "main",
    "model": None,
    "repo": None,
    "prompt": "",
    "timeout_ms": 1_800_000,
    "start_timeout_ms": 120_000,
    "catch_up_minutes": 120,
    "timezone": "UTC",
    "on_missed": "log",
    "notify_policy": "terminal",
    "failure_markers": None,
    "fallback_model": None,
    "checks": None,
    "target": None,
    "max_workers_per_tick": 3,
    "max_targets_per_run": 1,
    "max_attempts_per_target": 3,
    "repository": None,
    "kind": "routine",
    "prompt_file": None,
    "deadline_ms": None,
    "tmp_hygiene": None,
    "verify": None,
    "pick": None,
    # kind: audit (issue 057). None for every other kind.
    "audit": None,
    "max_findings_per_dispatch": 10,
    "ledger_retention_days": 90,
    "adopt_baseline": True,
    "fix_prompt": "",
    # `pick: my_open_prs` (issues 055, 076). None for every other job.
    "select": None,
    "include_auto_branches": False,
    # `pick: oldest_unreviewed_pr` (issue 101). Empty for every other job.
    "pick_skip_labels": (),
}


class ConfigError(ValueError):
    """Raised for any problem with jobs.yaml — unknown keys, bad cron, duplicate names, etc."""


DEFAULT_TMP_DIR = "/tmp"
DEFAULT_MAX_AGE_S = 3600

# Retention defaults (issue 021). Rotation is OFF by default: the mechanism ships so an
# operator can turn it on when the day comes, not so it runs on day one. The prune window
# is generous on purpose — it only ever applies to an explicit `prune reports --yes`.
DEFAULT_REPORTS_MAX_AGE_DAYS = 90

# `history_max_bytes` under this would rotate on essentially every tick (a 5-minute tick
# appending a handful of lines per run crosses 1 MiB in well under a day). A soft
# `validate` warning, not a load error — same posture as the $ROUTINE_REPORT checks.
TINY_HISTORY_MAX_BYTES = 1_048_576  # 1 MiB

# The GitHub logins whose review feedback an unattended agent may act on when
# `trusted_review_authors:` is absent. Copilot's PR reviewer posts as this login (a `Bot`
# whose `authorAssociation` is `NONE`, so the login is the only usable signal). The
# authenticated `gh` user is always added on top at runtime
# (`auto_fix.effective_trusted_authors`), so it is never listed here.
DEFAULT_TRUSTED_REVIEW_AUTHORS: tuple[str, ...] = ("copilot-pull-request-reviewer",)


@dataclass(frozen=True, slots=True)
class TmpHygieneConfig:
    """Configuration for /tmp age-based cleanup (issue 027)."""

    enabled: bool = True
    max_age_s: int = DEFAULT_MAX_AGE_S
    tmp_dir: str = DEFAULT_TMP_DIR


@dataclass(frozen=True, slots=True)
class Retention:
    """State-dir retention policy (issue 021).

    A top-level block, deliberately NOT a per-job key and NOT a `defaults:` entry: rotation
    is a property of *one* file, so merging it under every job would be semantically wrong.

      history_max_bytes:    roll history.jsonl past this size. None = off.
      history_max_age_days: roll it once its oldest record is this old. None = off.
      reports_max_age_days: default window for `prune reports`.
    """

    history_max_bytes: int | None = None
    history_max_age_days: int | None = None
    reports_max_age_days: int = DEFAULT_REPORTS_MAX_AGE_DAYS


@dataclass(frozen=True, slots=True)
class SpawnAlias:
    """One cold-start target alias (issue 024): a Telegram-facing name resolving to the
    checkout an agent should be started against via ``telegram_spawn.handle_spawn_message``.

    ``alias`` is the token a phone types in ``/run <alias>``; it is validated against the
    same ``[a-z][a-z0-9_-]*`` shape the parser enforces, so it can never be interpolated
    into a shell. ``agent_kind``/``workspace``/``base``/``model`` mirror the ``Job`` fields
    they map onto; ``base`` is the branch a ``worktree`` spawn branches from. A message's
    own harness/model (``/run <alias> [harness] [model]``) overrides these defaults."""

    alias: str
    repo: Path
    agent_kind: str = "claude"
    workspace: WorkspaceMode = "worktree"
    base: str = "main"
    model: str | None = None


@dataclass(frozen=True, slots=True)
class TelegramSpawn:
    """The ``telegram_spawn:`` block (issue 024): the single allowlisted private-chat
    ``chat_id`` that may cold-start a session, plus the static alias map it may resolve.

    A missing block (``RoutinesConfig.telegram_spawn is None``) means the feature is not
    configured at all — the bridge simply has no spawn entrypoint. A present block with an
    empty/absent ``allowed_chat_id`` is a load error (fail-closed, never allow-all)."""

    allowed_chat_id: str
    aliases: tuple[SpawnAlias, ...] = ()

    def alias(self, name: str) -> SpawnAlias | None:
        for a in self.aliases:
            if a.alias == name:
                return a
        return None


GateCheckKind = Literal["pr_health", "command", "github_event"]


class GithubEventMatch(TypedDict, total=False):
    """The validated keys of a `github_event.match` mapping (VALID_GITHUB_EVENT_MATCH_KEYS)."""

    label: str
    branch: str
    author: str


@dataclass(frozen=True, slots=True)
class GateCheck:
    """A single check in the unified gate model."""

    kind: GateCheckKind
    command: str | None = None
    timeout_ms: int = 120_000
    # -- kind: github_event (issue 014) -----------------------------------------
    # The poll predicate's own knobs: a closed `query` string, an optional explicit
    # `repo: owner/repo` (default: the job's repo), and a `match` mapping validated
    # against VALID_GITHUB_EVENT_MATCH_KEYS. `timeout_ms` bounds one poll.
    query: str | None = None
    repo: str | None = None
    match: GithubEventMatch | None = None


@dataclass(frozen=True, slots=True)
class AuditSpec:
    """The audit half of a kind: audit job (issue 057 Phase A).

    Exactly one of ``skill``/``command`` is set (validated at load):
    - ``skill`` names a Claude/agent skill the run should execute (e.g. ``type-health``).
    - ``command`` is a shell command whose stdout is the audit.

    Both write the report to ``$ROUTINE_REPORT`` and the findings manifest to
    ``$ROUTINE_FINDINGS``. ``timeout_ms`` bounds the audit run itself, distinct from
    the fix worker's ``Job.timeout_ms``."""

    skill: str | None = None
    command: str | None = None
    timeout_ms: int = 1_800_000


class JobInvariantError(RuntimeError):
    """A `Job` lacks a field its `kind` requires. `load_config` rejects such a job, so this
    only fires on a `Job` built without validation (a programming error, not a bad file)."""


@dataclass(frozen=True, slots=True)
class Job:
    name: str
    enabled: bool
    # The cron trigger (issue 075); None for a job that only fires on an event or a request.
    cron: str | None
    repo: Path
    workspace: WorkspaceMode
    base: str
    agent_kind: str
    model: str | None
    prompt: str | None  # None = no prompt set (engine default, or empty for a routine)
    timeout_ms: int
    start_timeout_ms: int
    catch_up_minutes: int
    timezone: str
    on_missed: OnMissed
    # Notification policy (issue 009): "always" | "terminal" (default) | "on-finding" |
    # "on-failure". Governs tick.py's terminal-state `_notify()` calls; `on_missed` is
    # unaffected — see tick._notify_gate.
    notify_policy: NotifyPolicy = "terminal"
    # Optional git URL for managed clone lifecycle.
    repository: str | None = None
    # Screen markers scanned after a failed prompt wait and after a settled opencode run with
    # no report (docs/failure-reaping.md §3.2). None = runner.DEFAULT_FAILURE_MARKERS.
    failure_markers: tuple[str, ...] | None = None
    # Model retried once, under a fresh run_id, when the primary run fails with reason
    # "quota_exhausted" (tick._process_job). None = no fallback attempt. Usually set under
    # `defaults:` so every job sharing a provider's free-tier pool shares one fallback provider.
    fallback_model: str | None = None
    # Unified gate model: ordered checks that gate the fix agent (None = plain job).
    checks: tuple[GateCheck, ...] | None = None
    # Inferred from check kinds or explicit override: "pr" | "base".
    target: JobTarget | None = None
    # Dispatch cap per tick.
    max_workers_per_tick: int = 3
    # How many targets one routine run acts on (issue 076): one agent per target, in turn,
    # inside the occurrence. Above 1 needs a multi-target selector (`pick: my_open_prs`).
    max_targets_per_run: int = 1
    # Retry budget keyed per target (per gate branch for base, per PR number for pr).
    max_attempts_per_target: int = 3
    # Scheduling-only mode discriminator (issue 026, unified in 049):
    # "routine" | "gated" | "pipeline" | "audit". kind is the exhaustive single
    # source of truth for how a job is dispatched; it never serializes into history.jsonl
    # (records store job name / state / run_id / outcome extras; status/scheduled join
    # live config + history by job name only — see cli.py:432-434 / cli.py:481).
    kind: JobKind = "routine"
    # Prompt source file, read by the pipeline launcher script (not by `load_config`).
    # Required for kind: pipeline; a plain routine may also use it as an I/O convenience.
    prompt_file: str | None = None
    # Orchestrator wall-clock budget in ms, feeding the generated systemd unit's
    # RuntimeMaxSec and the reconcile-staleness bound in tick._process_pipeline_job.
    # Required for kind: pipeline; unused for kind: routine (job.timeout_ms applies instead).
    deadline_ms: int | None = None
    # The `tmp_hygiene:` block as merged under this job (issue 027), kept for validation
    # only. The tick's reap reads `RoutinesConfig.tmp_hygiene`; a per-job value is
    # ignored because the reap runs once per tick, not per job.
    tmp_hygiene: TmpHygieneConfig | None = None
    # Per-job retry for transient failures (issue 008): total extra attempts after
    # the first failure. 0 = no retries (default). NOT inheritable via defaults.yaml.
    retry_attempts: int = 0
    # Whitelist of RunOutcome.reason values eligible for retry. None = no eligible
    # reasons (so retry_attempts is inert). NOT inheritable via defaults.yaml.
    retry_on: tuple[str, ...] | None = None
    # -- kind: audit (issue 057) ---------------------------------------------------
    # The audit command/skill and its own timeout. Required for kind: audit, None
    # otherwise. NOT inheritable via defaults.yaml (per-job identity).
    audit: AuditSpec | None = None
    # Max findings dispatched for a fix in a single cycle (the rest wait, most severe
    # first). Bounds the PR blast radius of one audit night.
    max_findings_per_dispatch: int = 10
    # Resolved-ledger entries older than this are pruned. Open entries are never pruned.
    ledger_retention_days: int = 90
    # On a cold start (no ledger): adopt the current findings as the baseline and
    # dispatch nothing. False = treat the first report as the first dispatch set.
    adopt_baseline: bool = True
    # The fix worker's prompt template, seeded with $ROUTINE_FINDINGS. None = the
    # built-in default. NOT inheritable via defaults.yaml.
    fix_prompt: str | None = None
    # -- pick: my_open_prs (issues 055, 076) ----------------------------------------
    # Which PR sets to watch: a non-empty, duplicate-free subset of
    # {author, review_requested}. Required for `pick: my_open_prs`, None otherwise.
    select: tuple[ReviewSelectMode, ...] | None = None
    # Opt in to reviewing `auto/*` (pipeline-owned) branches too; default off so a
    # pipeline PR is never reviewed twice.
    include_auto_branches: bool = False
    # Post-run verify gates (issue 071), run by `runner.execute_run` after the agent settles
    # with a report; any failure makes the run `failed` (`verify_failed:<gate>`). Only a
    # routine job honors it. Inheritable via defaults.yaml; an explicit `[]` opts out.
    verify: tuple[VerifyGate, ...] = ()
    # The `verify` a non-routine job inherited from defaults.yaml and does not honor. Kept
    # so `validate` can say so instead of dropping it silently.
    ignored_verify: tuple[VerifyGate, ...] = ()
    # Target selector (issue 073), run before dispatch by `tick._run_routine` (the tick
    # and `herdr-routines run` both land there, issue 074): no target skips the run
    # (`no_target`), a target reaches the prompt as $ROUTINE_TARGET and the verify gates.
    # Only a routine job honors it. Inheritable via defaults.yaml; an explicit null opts out.
    pick: TargetSelector | None = None
    # The `pick` a non-routine job inherited from defaults.yaml and does not honor, kept so
    # `validate` can say so instead of dropping it silently.
    ignored_pick: TargetSelector | None = None
    # Labels that exempt a PR from `oldest_unreviewed_pr` (issue 101): a PR carrying any
    # of them is skipped, matched case-insensitively by whole name. Empty = no skip, so
    # selection is unchanged. NOT inheritable via defaults.yaml (it needs one exact pick).
    pick_skip_labels: tuple[str, ...] = ()
    # Event trigger (issue 075): a `github_event` query polled every tick, firing the job
    # once per new matching event. Reuses issue 014's check shape and `last_seen_event_ids`.
    trigger_event: GateCheck | None = None
    # Request trigger (issue 075): the job may be started by Telegram `/job <name>`.
    request: bool = False

    @property
    def agent_name(self) -> str:
        return f"rt-{self.name}"

    def _missing(self, field: str) -> JobInvariantError:
        return JobInvariantError(
            f"job {self.name!r}: kind: {self.kind} requires {field!r}"
        )

    def require_audit(self) -> AuditSpec:
        if self.audit is None:
            raise self._missing("audit")
        return self.audit

    def require_checks(self) -> tuple[GateCheck, ...]:
        if self.checks is None:
            raise self._missing("checks")
        return self.checks

    def require_target(self) -> JobTarget:
        if self.target is None:
            raise self._missing("target")
        return self.target

    def require_deadline_ms(self) -> int:
        if self.deadline_ms is None:
            raise self._missing("deadline_ms")
        return self.deadline_ms

    def require_prompt_file(self) -> str:
        if self.prompt_file is None:
            raise self._missing("prompt_file")
        return self.prompt_file


@dataclass(frozen=True, slots=True)
class RoutinesConfig:
    jobs: tuple[Job, ...] = field(default_factory=tuple)
    # Per-file errors from directory loader (empty for single-file or clean directory load).
    errors: tuple[str, ...] = field(default_factory=tuple)
    # Rotation / prune policy (issue 021). Defaults mean "rotate nothing, prune at 90 days
    # if explicitly asked" — a config that never mentions `retention:` behaves exactly as
    # it did before this block existed.
    retention: Retention = field(default_factory=Retention)
    # Cold-start spawn config (issue 024). None = the Telegram spawn entrypoint is not
    # configured; a present block must carry a non-empty `allowed_chat_id`.
    telegram_spawn: TelegramSpawn | None = None
    # Review-comment and PR authors whose text unattended agents may act on (pr_health
    # auto-fix, pipeline stage 7). A configured list replaces the default; the
    # authenticated `gh` user is always trusted on top of it.
    trusted_review_authors: tuple[str, ...] = DEFAULT_TRUSTED_REVIEW_AUTHORS
    # /tmp reap run once at the start of every tick (issue 027), read from the
    # `defaults:` block (`defaults.yaml` in a jobs.d/ layout). Absent = reap with the
    # built-in defaults; `enabled: false` turns it off.
    tmp_hygiene: TmpHygieneConfig = field(default_factory=TmpHygieneConfig)

    def job(self, name: str) -> Job | None:
        for j in self.jobs:
            if j.name == name:
                return j
        return None


def default_repos_dir() -> Path:
    """Resolve the managed repos base dir, following the same
    ``HERDR_PLUGIN_STATE_DIR`` pattern as ``history.default_history_path``."""
    plugin_dir = os.environ.get("HERDR_PLUGIN_STATE_DIR")
    base = (
        Path(plugin_dir)
        if plugin_dir
        else Path.home() / ".local" / "state" / "herdr-routines"
    )
    return base / "repos"


def default_config_path() -> Path:
    """Resolve the config base path: ``--config``, ``$HERDR_PLUGIN_CONFIG_DIR/jobs.d``,
    or ``~/.config/herdr-routines/jobs.d``.

    The returned path may be a *directory* (``jobs.d/`` layout) or a *file* (legacy
    ``jobs.yaml``).  Callers should pass it straight to :func:`load_config` which
    auto-detects the shape.

    The middle entry is forethought for the optional plugin manifest described in
    docs/plan-v1.md §8.4 — it costs nothing now and keeps that door open later.
    """
    plugin_dir = os.environ.get("HERDR_PLUGIN_CONFIG_DIR")
    if plugin_dir:
        return Path(plugin_dir) / "jobs.d"
    return Path.home() / ".config" / "herdr-routines" / "jobs.d"


def load_config(path: Path) -> RoutinesConfig:
    """Load and fully validate config from *path*.

    *path* may point to a **directory** (``jobs.d/`` layout) or a **file** (legacy
    ``jobs.yaml``).  When it is a directory, :func:`load_config_dir` is used.  When it
    is a file, the legacy single-file loader runs with a deprecation warning.

    Raises :class:`ConfigError` on any problem.
    """
    if path.is_dir():
        return load_config_dir(path)

    # Legacy single-file path — still supported but deprecated.
    warnings.warn(
        f"Loading config from a single file ({path}) is deprecated. "
        "Migrate to a jobs.d/ directory layout.",
        DeprecationWarning,
        stacklevel=2,
    )
    return _load_config_file(path)


def _load_config_file(path: Path) -> RoutinesConfig:
    """Legacy single-file loader (``jobs.yaml``).  Raises :class:`ConfigError` on any problem."""
    try:
        raw_text = path.read_text()
    except OSError as e:
        raise ConfigError(f"cannot read config file {path}: {e}") from e

    try:
        raw = yaml.safe_load(raw_text)
    except yaml.YAMLError as e:
        raise ConfigError(f"invalid YAML in {path}: {e}") from e

    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise ConfigError(f"{path}: top-level document must be a mapping")

    version = raw.get("version", 1)
    if version != 1:
        raise ConfigError(
            f"unsupported config version: {version!r} (only 1 is supported)"
        )

    unknown_top = set(raw) - {
        "version",
        "defaults",
        "jobs",
        "retention",
        "telegram_spawn",
        "trusted_review_authors",
    }
    if unknown_top:
        raise ConfigError(f"unknown top-level key(s): {sorted(unknown_top)}")

    raw_retention = raw.get("retention") or {}
    if not isinstance(raw_retention, dict):
        raise ConfigError("'retention' must be a mapping")
    retention = _build_retention(raw_retention, "retention")

    raw_defaults = raw.get("defaults") or {}
    if not isinstance(raw_defaults, dict):
        raise ConfigError("'defaults' must be a mapping")
    unknown_defaults = set(raw_defaults) - _DEFAULTS_ALLOWED_KEYS
    if unknown_defaults:
        raise ConfigError(
            f"unknown key(s) under 'defaults': {sorted(unknown_defaults)}"
        )

    raw_tmp_hygiene = raw_defaults.get("tmp_hygiene")
    tmp_hygiene = (
        _build_tmp_hygiene(raw_tmp_hygiene, "defaults")
        if raw_tmp_hygiene is not None
        else TmpHygieneConfig()
    )

    raw_jobs = raw.get("jobs") or []
    if not isinstance(raw_jobs, list):
        raise ConfigError("'jobs' must be a list")

    jobs: list[Job] = []
    seen_names: set[str] = set()
    for i, raw_job in enumerate(raw_jobs):
        if not isinstance(raw_job, dict):
            raise ConfigError(f"jobs[{i}] must be a mapping")
        job = _build_job(raw_job, raw_defaults, index=i)
        if job.name in seen_names:
            raise ConfigError(f"duplicate job name: {job.name!r}")
        seen_names.add(job.name)
        jobs.append(job)

    raw_telegram = raw.get("telegram_spawn")
    telegram_spawn = (
        _build_telegram_spawn(raw_telegram, "telegram_spawn")
        if raw_telegram is not None
        else None
    )

    raw_trusted = raw.get("trusted_review_authors")
    trusted_review_authors = (
        _build_trusted_review_authors(raw_trusted, "trusted_review_authors")
        if raw_trusted is not None
        else DEFAULT_TRUSTED_REVIEW_AUTHORS
    )

    return RoutinesConfig(
        jobs=tuple(jobs),
        retention=retention,
        telegram_spawn=telegram_spawn,
        trusted_review_authors=trusted_review_authors,
        tmp_hygiene=tmp_hygiene,
    )


def load_config_dir(path: Path) -> RoutinesConfig:
    """Load config from a ``jobs.d/`` directory layout.

    Directory contract::

        <path>/
            defaults.yaml    # optional; shared fields merged under each job
            retention.yaml   # optional; rotation / prune policy (issue 021)
            telegram_spawn.yaml          # optional; the `telegram_spawn:` block
            trusted_review_authors.yaml  # optional; a bare list of GitHub logins
            <name>.yaml     # one per job; filename stem is the canonical name

    Discovery is deterministic (``sorted()`` glob).  Every non-job file above
    (``_NON_JOB_FILENAMES``) is excluded from the job file list.

    Per-file YAML syntax errors surface the file name and do **not** prevent other
    jobs from loading (for diagnostics).  Unknown keys or bad values in one file also
    skip that file and continue.

    Raises :class:`ConfigError` if the directory does not exist.
    """
    if not path.is_dir():
        raise ConfigError(f"config directory does not exist: {path}")

    # --- load defaults.yaml (optional) -------------------------------------------
    defaults_path = path / "defaults.yaml"
    raw_defaults: dict[str, object] = {}
    if defaults_path.exists():
        raw_defaults = _load_yaml_or_error(defaults_path, kind="defaults")
        _validate_defaults_keys(raw_defaults, defaults_path)
    raw_tmp_hygiene = raw_defaults.get("tmp_hygiene")
    tmp_hygiene = (
        _build_tmp_hygiene(raw_tmp_hygiene, str(defaults_path))
        if raw_tmp_hygiene is not None
        else TmpHygieneConfig()
    )

    # --- load retention.yaml (optional, issue 021) -------------------------------
    retention_path = path / _RETENTION_FILENAME
    retention = Retention()
    if retention_path.exists():
        raw_retention = _load_yaml_or_error(retention_path, kind="retention")
        retention = _build_retention(raw_retention, str(retention_path))

    # --- load telegram_spawn.yaml (optional, issue 024) --------------------------
    telegram_spawn: TelegramSpawn | None = None
    telegram_path = path / _TELEGRAM_SPAWN_FILENAME
    if telegram_path.exists():
        raw_telegram = _load_yaml_or_error(telegram_path, kind="telegram_spawn")
        telegram_spawn = _build_telegram_spawn(raw_telegram, str(telegram_path))

    # --- load trusted_review_authors.yaml (optional) -----------------------------
    trusted_review_authors = DEFAULT_TRUSTED_REVIEW_AUTHORS
    trusted_path = path / _TRUSTED_REVIEW_AUTHORS_FILENAME
    if trusted_path.exists():
        raw_trusted = _load_yaml_document(trusted_path)
        if raw_trusted is not None:
            trusted_review_authors = _build_trusted_review_authors(
                raw_trusted, str(trusted_path)
            )

    # --- discover job files (sorted, exclude the two non-job files) ---------------
    job_files = sorted(
        p for p in path.glob("*.yaml") if p.name not in _NON_JOB_FILENAMES
    )

    jobs: list[Job] = []
    seen_names: set[str] = set()
    errors: list[str] = []

    for job_file in job_files:
        try:
            raw_job = _load_yaml_or_error(job_file, kind="job")
        except ConfigError as e:
            errors.append(str(e))
            continue

        # --- filename / name contract -------------------------------------------
        stem = job_file.stem
        if not NAME_RE.match(stem):
            errors.append(
                f"{job_file}: filename stem {stem!r} does not match {NAME_RE.pattern}"
            )
            continue

        name_in_file = raw_job.get("name")
        if name_in_file is not None:
            if not isinstance(name_in_file, str):
                errors.append(f"{job_file}: 'name' must be a string")
                continue
            if name_in_file != stem:
                errors.append(
                    f"{job_file}: 'name' key {name_in_file!r} does not match "
                    f"filename stem {stem!r}"
                )
                continue
        else:
            # No 'name' key — filename stem is the canonical name.
            raw_job["name"] = stem

        try:
            job = _build_job(
                raw_job, raw_defaults, index=len(jobs), label_prefix=job_file.name
            )
        except ConfigError as e:
            errors.append(str(e))
            continue

        # Defensive: the filename=name contract (stem == name) makes duplicates
        # impossible across different files, but this guard stays as a safety net
        # in case the contract is relaxed in the future.
        if job.name in seen_names:
            errors.append(f"duplicate job name: {job.name!r} (from {job_file})")
            continue
        seen_names.add(job.name)
        jobs.append(job)

    if errors:
        for err in errors:
            log.warning("config: %s", err)

    return RoutinesConfig(
        jobs=tuple(jobs),
        errors=tuple(errors),
        retention=retention,
        telegram_spawn=telegram_spawn,
        trusted_review_authors=trusted_review_authors,
        tmp_hygiene=tmp_hygiene,
    )


def _load_yaml_document(path: Path) -> object:
    """Read and parse one YAML file into whatever document it holds (``None`` when
    empty). Raises :class:`ConfigError` with the file name embedded."""
    try:
        text = path.read_text()
    except OSError as e:
        raise ConfigError(f"cannot read {path}: {e}") from e
    try:
        return yaml.safe_load(text)
    except yaml.YAMLError as e:
        raise ConfigError(f"{path}: YAML syntax error: {e}") from e


def _load_yaml_or_error(path: Path, *, kind: str) -> dict[str, object]:
    """Read and parse a single YAML file that must hold a mapping.  Raises
    :class:`ConfigError` with the file name embedded for clear diagnostics.  *kind*
    ("defaults" | "retention" | "job") only shapes the error message."""
    raw = _load_yaml_document(path)
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ConfigError(
            f"{path}: {kind} file must be a mapping, got {type(raw).__name__}"
        )
    return raw


def _validate_defaults_keys(raw: Mapping[str, object], path: Path) -> None:
    """Reject unknown keys in ``defaults.yaml`` (same contract as the legacy top-level
    ``defaults:`` block)."""
    unknown = set(raw) - _DEFAULTS_ALLOWED_KEYS
    if unknown:
        raise ConfigError(f"{path}: unknown key(s): {sorted(unknown)}")


def _validate_retention_keys(raw: Mapping[str, object], label: str) -> None:
    """Reject unknown keys under `retention` (same contract for the top-level block and for
    ``retention.yaml``). *label* is the file path, or "retention" for the inline block."""
    unknown = set(raw) - _RETENTION_ALLOWED_KEYS
    if unknown:
        raise ConfigError(f"{label}: unknown key(s): {sorted(unknown)}")


def _build_retention(raw: Mapping[str, object], label: str) -> Retention:
    """Build a :class:`Retention` from a parsed retention mapping. Validates the unknown key
    set first, so a typo is reported as a typo rather than as a type error on `None`."""
    _validate_retention_keys(raw, label)

    def _optional_positive_int(key: str) -> int | None:
        value = raw.get(key)
        if value is None:
            return None
        if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
            raise ConfigError(f"{label}: '{key}' must be a positive integer or null")
        return value

    reports_max_age_days = raw.get("reports_max_age_days", DEFAULT_REPORTS_MAX_AGE_DAYS)
    if (
        not isinstance(reports_max_age_days, int)
        or isinstance(reports_max_age_days, bool)
        or reports_max_age_days <= 0
    ):
        raise ConfigError(f"{label}: 'reports_max_age_days' must be a positive integer")
    return Retention(
        history_max_bytes=_optional_positive_int("history_max_bytes"),
        history_max_age_days=_optional_positive_int("history_max_age_days"),
        reports_max_age_days=reports_max_age_days,
    )


def _build_tmp_hygiene(raw: object, label: str) -> TmpHygieneConfig:
    """Build a :class:`TmpHygieneConfig` from a parsed ``tmp_hygiene:`` mapping (issue
    027). Omitted keys take the built-in defaults, so ``tmp_hygiene: {}`` reaps exactly as
    an absent block does."""
    if not isinstance(raw, dict):
        raise ConfigError(f"{label}: 'tmp_hygiene' must be a mapping or null")
    unknown = set(raw) - {"enabled", "max_age_s", "tmp_dir"}
    if unknown:
        raise ConfigError(
            f"{label}: 'tmp_hygiene' has unknown key(s): {sorted(unknown)}"
        )
    enabled = raw.get("enabled", True)
    if not isinstance(enabled, bool):
        raise ConfigError(f"{label}: 'tmp_hygiene.enabled' must be a boolean")
    max_age_s = raw.get("max_age_s", DEFAULT_MAX_AGE_S)
    if not isinstance(max_age_s, int) or isinstance(max_age_s, bool) or max_age_s <= 0:
        raise ConfigError(
            f"{label}: 'tmp_hygiene.max_age_s' must be a positive integer"
        )
    tmp_dir = raw.get("tmp_dir", DEFAULT_TMP_DIR)
    if not isinstance(tmp_dir, str) or not tmp_dir:
        raise ConfigError(f"{label}: 'tmp_hygiene.tmp_dir' must be a non-empty string")
    return TmpHygieneConfig(enabled=enabled, max_age_s=max_age_s, tmp_dir=tmp_dir)


def _build_trusted_review_authors(raw: object, label: str) -> tuple[str, ...]:
    """Validate a ``trusted_review_authors`` value: a list of non-empty GitHub logins.

    A bare string is rejected rather than iterated, so ``trusted_review_authors: alice``
    cannot silently become the set of single characters. An empty list is allowed: it
    means "only the authenticated gh user". Duplicates are dropped, order kept."""
    if not isinstance(raw, list):
        raise ConfigError(
            f"{label}: 'trusted_review_authors' must be a list of GitHub logins"
        )
    logins: list[str] = []
    for i, entry in enumerate(raw):
        if not isinstance(entry, str) or not entry.strip():
            raise ConfigError(
                f"{label}: trusted_review_authors[{i}] must be a non-empty string"
            )
        login = entry.strip()
        if login not in logins:
            logins.append(login)
    return tuple(logins)


def _build_telegram_spawn(raw: object, label: str) -> TelegramSpawn:
    """Build a :class:`TelegramSpawn` from a parsed ``telegram_spawn:`` mapping (issue 024).

    Fails closed: a missing/empty ``allowed_chat_id`` is a load error, never "allow all",
    and so is a non-private one (see ``is_private_chat_id``): only a 1:1 chat may be
    allowlisted, since a group id would let every member of the group spawn. Each alias resolves to an existing git checkout; a bad repo or a duplicated alias is
    rejected here, at load time, rather than at spawn time on someone's phone."""
    if not isinstance(raw, dict):
        raise ConfigError(f"{label}: 'telegram_spawn' must be a mapping")
    unknown = set(raw) - _TELEGRAM_SPAWN_ALLOWED_KEYS
    if unknown:
        raise ConfigError(f"{label}: unknown key(s): {sorted(unknown)}")

    allowed_raw = raw.get("allowed_chat_id")
    if allowed_raw is None:
        raise ConfigError(
            f"{label}: 'allowed_chat_id' is required (refusing to treat unset as allow-all)"
        )
    allowed = str(allowed_raw).strip()
    if not allowed:
        raise ConfigError(f"{label}: 'allowed_chat_id' must be non-empty")
    if isinstance(allowed_raw, bool) or not is_private_chat_id(allowed):
        raise ConfigError(
            f"{label}: 'allowed_chat_id' must be a private 1:1 chat id (a positive "
            f"integer), got {allowed!r}; group, supergroup and channel ids are negative "
            "and are rejected because every member of such a chat could spawn"
        )

    raw_aliases = raw.get("aliases") or []
    if not isinstance(raw_aliases, list):
        raise ConfigError(f"{label}: 'aliases' must be a list")

    aliases: list[SpawnAlias] = []
    seen: set[str] = set()
    for i, raw_alias in enumerate(raw_aliases):
        alias = _build_spawn_alias(raw_alias, label=f"{label}: aliases[{i}]")
        if alias.alias in seen:
            raise ConfigError(f"{label}: duplicate alias {alias.alias!r}")
        seen.add(alias.alias)
        aliases.append(alias)
    return TelegramSpawn(allowed_chat_id=allowed, aliases=tuple(aliases))


def _build_spawn_alias(raw: object, *, label: str) -> SpawnAlias:
    if not isinstance(raw, dict):
        raise ConfigError(f"{label}: alias record must be a mapping")
    unknown = set(raw) - _SPAWN_ALIAS_ALLOWED_KEYS
    if unknown:
        raise ConfigError(f"{label}: unknown key(s): {sorted(unknown)}")

    alias = raw.get("alias")
    if not isinstance(alias, str) or not NAME_RE.match(alias):
        raise ConfigError(
            f"{label}: 'alias' must match {NAME_RE.pattern} (max 24 chars)"
        )

    repo_raw = raw.get("repo")
    if not isinstance(repo_raw, str) or not repo_raw:
        raise ConfigError(f"{label} ({alias!r}): 'repo' is required")
    repo = Path(repo_raw).expanduser()
    if not repo.exists():
        raise ConfigError(f"{label} ({alias!r}): repo path does not exist: {repo_raw}")
    if not (repo / ".git").exists():
        raise ConfigError(
            f"{label} ({alias!r}): repo path is not a git checkout: {repo_raw}"
        )

    agent_kind = raw.get("agent_kind", "claude")
    if not _is_choice(agent_kind, VALID_AGENT_KINDS):
        raise ConfigError(
            f"{label} ({alias!r}): 'agent_kind' must be one of {sorted(VALID_AGENT_KINDS)}"
        )
    workspace = raw.get("workspace", "worktree")
    if not _is_choice(workspace, VALID_WORKSPACE_MODES):
        raise ConfigError(
            f"{label} ({alias!r}): 'workspace' must be one of "
            f"{sorted(VALID_WORKSPACE_MODES)}"
        )
    base = raw.get("base", "main")
    if not isinstance(base, str) or not base:
        raise ConfigError(f"{label} ({alias!r}): 'base' must be a non-empty string")
    model = raw.get("model")
    if model is not None and (not isinstance(model, str) or not model):
        raise ConfigError(f"{label} ({alias!r}): 'model' must be a non-empty string")
    if model is not None and agent_kind not in MODEL_SELECTABLE_KINDS:
        raise ConfigError(
            f"{label} ({alias!r}): 'model' is not supported for agent_kind "
            f"{agent_kind!r} (supported: {sorted(MODEL_SELECTABLE_KINDS)})"
        )
    if model is not None and (bad := _check_model_form(model, agent_kind)):
        raise ConfigError(f"{label} ({alias!r}): {bad}")
    return SpawnAlias(
        alias=alias,
        repo=repo,
        agent_kind=agent_kind,
        workspace=workspace,
        base=base,
        model=model,
    )


_REPO_URL_PREFIXES = ("https://", "ssh://", "git@", "git://")


def _is_valid_repo_url(value: str) -> bool:
    """Check if value looks like a git URL (not a bare path)."""
    return any(value.startswith(p) for p in _REPO_URL_PREFIXES)


def _build_github_event_check(evt: object, label: str, where: str) -> GateCheck:
    """Parse one `github_event` mapping (issue 014) into a `GateCheck`. `where` names it in
    errors: `checks[0]` for a gated check, `trigger.event` for an event trigger (issue 075)."""
    if evt is not None:
        if not isinstance(evt, dict):
            raise ConfigError(
                f"{label}: '{where}.github_event' must be a mapping or null"
            )
    else:
        evt = {}
    unknown_evt = set(evt) - {"query", "repo", "match", "timeout_ms"}
    if unknown_evt:
        raise ConfigError(
            f"{label}: '{where}.github_event' has unknown key(s): {sorted(unknown_evt)}"
        )
    evt_query = evt.get("query")
    if not _is_choice(evt_query, VALID_GITHUB_EVENT_QUERIES):
        raise ConfigError(
            f"{label}: '{where}.query' must be one of "
            f"{sorted(VALID_GITHUB_EVENT_QUERIES)}"
        )
    evt_repo = evt.get("repo")
    if evt_repo is not None and (
        not isinstance(evt_repo, str) or not re.fullmatch(r"[^/\s]+/[^/\s]+", evt_repo)
    ):
        raise ConfigError(f"{label}: '{where}.repo' must be 'owner/name' or null")
    evt_match = evt.get("match")
    if evt_match is None:
        evt_match = {}
    if not isinstance(evt_match, dict):
        raise ConfigError(f"{label}: '{where}.match' must be a mapping or null")
    unknown_match = set(evt_match) - VALID_GITHUB_EVENT_MATCH_KEYS
    if unknown_match:
        raise ConfigError(
            f"{label}: '{where}.match' has unknown key(s): {sorted(unknown_match)}"
        )
    for match_key, match_value in evt_match.items():
        if not isinstance(match_value, str) or not match_value:
            raise ConfigError(
                f"{label}: '{where}.match.{match_key}' must be a non-empty string"
            )
    # An issue has no head branch, so `branch` could never match one.
    if evt_query == "issues:opened" and "branch" in evt_match:
        raise ConfigError(
            f"{label}: '{where}.match.branch' does not apply to query issues:opened"
        )
    parsed_match = GithubEventMatch()
    if "label" in evt_match:
        parsed_match["label"] = evt_match["label"]
    if "branch" in evt_match:
        parsed_match["branch"] = evt_match["branch"]
    if "author" in evt_match:
        parsed_match["author"] = evt_match["author"]
    et = evt.get("timeout_ms", 120_000)
    if not isinstance(et, int) or isinstance(et, bool) or et <= 0:
        raise ConfigError(f"{label}: '{where}.timeout_ms' must be a positive integer")
    return GateCheck(
        kind="github_event",
        query=evt_query,
        repo=evt_repo,
        match=parsed_match,
        timeout_ms=et,
    )


_TRIGGER_ALLOWED_KEYS = frozenset({"cron", "event", "request"})


def _build_trigger(
    raw_job: Mapping[str, object], label: str
) -> tuple[str | None, GateCheck | None, bool]:
    """Resolve a job's triggers (issue 075) to `(cron, event, request)`.

    `cron: X` is shorthand for `trigger: {cron: X}`; exactly one of the two spellings must
    be present. An explicit `trigger:` that fires nothing (`{}` or `{request: false}`) loads,
    and `validate` warns about it."""
    has_cron = "cron" in raw_job
    has_trigger = "trigger" in raw_job
    if has_cron and has_trigger:
        raise ConfigError(
            f"{label}: give 'cron' or 'trigger', not both ('cron: X' is shorthand "
            "for 'trigger: {cron: X}')"
        )
    if not (has_cron or has_trigger):
        raise ConfigError(f"{label}: missing required key: 'cron' or 'trigger'")

    if has_cron:
        raw_cron: object = raw_job["cron"]
        raw_event: object = None
        raw_request: object = False
    else:
        trigger = raw_job["trigger"]
        if not isinstance(trigger, dict):
            raise ConfigError(f"{label}: 'trigger' must be a mapping")
        unknown = set(trigger) - _TRIGGER_ALLOWED_KEYS
        if unknown:
            raise ConfigError(
                f"{label}: 'trigger' has unknown key(s): {sorted(unknown)}"
            )
        raw_cron = trigger.get("cron")
        raw_event = trigger.get("event")
        raw_request = trigger.get("request", False)

    cron: str | None = None
    if has_cron or raw_cron is not None:
        if not isinstance(raw_cron, str):
            raise ConfigError(f"{label}: 'cron' must be a string")
        try:
            croniter(raw_cron)
        except (ValueError, KeyError) as e:
            raise ConfigError(
                f"{label}: invalid cron expression {raw_cron!r}: {e}"
            ) from e
        cron = raw_cron

    event: GateCheck | None = None
    if raw_event is not None:
        if not isinstance(raw_event, dict) or set(raw_event) != {"github_event"}:
            raise ConfigError(
                f"{label}: 'trigger.event' must be a mapping with exactly "
                "'github_event'"
            )
        event = _build_github_event_check(
            raw_event["github_event"], label, "trigger.event"
        )

    if not isinstance(raw_request, bool):
        raise ConfigError(f"{label}: 'trigger.request' must be a boolean")
    return cron, event, raw_request


def _is_choice[T: str](value: object, choices: frozenset[T]) -> TypeGuard[T]:
    """True when `value` is one of `choices`.

    Use this instead of a bare `value not in choices`: a YAML list or mapping is
    unhashable, so the bare test raises TypeError before the ConfigError is reached
    (issue 087).
    """
    return isinstance(value, str) and value in choices


def _int_field(
    source: Mapping[str, object], key: str, label: str, *, positive: bool
) -> int:
    value = source[key]
    if (
        not isinstance(value, int)
        or isinstance(value, bool)
        or (value <= 0 if positive else value < 0)
    ):
        article = "a positive" if positive else "a non-negative"
        raise ConfigError(f"{label}: '{key}' must be {article} integer")
    return value


def _bool_field(source: Mapping[str, object], key: str, label: str) -> bool:
    value = source[key]
    if not isinstance(value, bool):
        raise ConfigError(f"{label}: '{key}' must be a boolean")
    return value


def _build_repo(
    merged: Mapping[str, object],
    raw_job: Mapping[str, object],
    label: str,
    name: str,
    review_sugar: bool,
) -> tuple[Path, str | None]:
    """Resolve `(repo, repository)`: the checkout path and the URL it is cloned from."""
    repo_raw = merged["repo"]
    repository = merged["repository"]

    if review_sugar:
        from herdr_routines.repos import default_repos_dir

        for not_applicable in ("repo", "repository", "workspace", "checks"):
            if not_applicable in raw_job:
                raise ConfigError(
                    f"{label}: '{not_applicable}' is not applicable to kind: review "
                    "(the job has no single checkout or gate; per-repo checkouts are "
                    "discovered at tick time)"
                )
        # Overload is safe only because `execute_run` skips `ensure_repo` for a run that
        # has a per-target placement (issue 076): `repo` is just the base dir per-repo
        # checkouts land under, `<base>/<owner>/<repo>`.
        repo = default_repos_dir()
        repository = None
    else:
        # URL-shape validation for repository
        if repository is not None:
            if not isinstance(repository, str) or not repository:
                raise ConfigError(f"{label}: 'repository' must be a non-empty string")
            if not _is_valid_repo_url(repository):
                raise ConfigError(
                    f"{label}: 'repository' must be a git URL "
                    "(https://, ssh://, git@host:, or git://) — bare paths rejected"
                )

        # Conditional repo requirement
        if repo_raw is None and repository is None:
            raise ConfigError(f"{label}: missing 'repo' or 'repository'")

        if repo_raw is None:
            # repository present, repo absent → derive deterministic path
            from herdr_routines.repos import default_repos_dir

            repo = default_repos_dir() / name
        else:
            if not isinstance(repo_raw, str) or not repo_raw:
                raise ConfigError(f"{label}: 'repo' must be a non-empty string path")
            repo = Path(repo_raw).expanduser()
    return repo, repository


def _build_models(
    merged: Mapping[str, object],
    raw_job: Mapping[str, object],
    label: str,
    agent_kind: object,
) -> tuple[str | None, str | None]:
    """Resolve `(model, fallback_model)`."""
    model = merged["model"]
    if model is not None and not isinstance(model, str):
        raise ConfigError(f"{label}: 'model' must be a string or null")
    if model is not None and agent_kind not in MODEL_SELECTABLE_KINDS:
        raise ConfigError(
            f"{label}: 'model' is not supported for agent_kind {agent_kind!r} "
            f"(supported: {sorted(MODEL_SELECTABLE_KINDS)})"
        )
    if model is not None and (bad := _check_model_form(model, agent_kind)):
        raise ConfigError(f"{label}: 'model': {bad}")

    fallback_model = merged["fallback_model"]
    if fallback_model is not None and not isinstance(fallback_model, str):
        raise ConfigError(f"{label}: 'fallback_model' must be a string or null")
    if fallback_model is not None and agent_kind not in MODEL_SELECTABLE_KINDS:
        if "fallback_model" in raw_job:
            # The job itself asked for this — an explicit mistake, not something a shared
            # default should paper over.
            raise ConfigError(
                f"{label}: 'fallback_model' is not supported for agent_kind {agent_kind!r} "
                f"(supported: {sorted(MODEL_SELECTABLE_KINDS)})"
            )
        # Inherited from defaults.yaml, which is deliberately shared across every job
        # (unlike `model`) so one entry can cover a whole provider's job set. A job whose
        # agent_kind doesn't support model selection at all shouldn't fail to load just
        # because the default doesn't apply to it — it's simply inert here.
        fallback_model = None
    if fallback_model is not None and (
        bad := _check_model_form(fallback_model, agent_kind)
    ):
        raise ConfigError(f"{label}: 'fallback_model': {bad}")
    return model, fallback_model


def _build_prompt(
    merged: Mapping[str, object], label: str, name: str, review_sugar: bool
) -> str | None:
    prompt = merged["prompt"]
    if not isinstance(prompt, str):
        raise ConfigError(f"{label}: 'prompt' must be a string")
    # An empty prompt is "not set"; whitespace-only stays a string (readers differ).
    prompt = prompt or None
    if review_sugar and prompt is None:
        # The engine review prompt as a template: the run fills in the target it was handed.
        # Imported here because auto_fix imports this module.
        from herdr_routines.auto_fix import build_review_prompt

        prompt = build_review_prompt(
            job_name=name,
            target_key="$ROUTINE_TARGET",
            url="$ROUTINE_TARGET_URL",
            report_path="$ROUTINE_REPORT",
        )
    return prompt


def _build_failure_markers(
    merged: Mapping[str, object], label: str
) -> tuple[str, ...] | None:
    failure_markers_raw = merged["failure_markers"]
    failure_markers: tuple[str, ...] | None = None
    if failure_markers_raw is not None:
        if not isinstance(failure_markers_raw, list) or not all(
            isinstance(m, str) and m for m in failure_markers_raw
        ):
            raise ConfigError(
                f"{label}: 'failure_markers' must be null or a list of non-empty strings"
            )
        failure_markers = tuple(failure_markers_raw)
    return failure_markers


def _build_checks(
    merged: Mapping[str, object], label: str
) -> tuple[tuple[GateCheck, ...] | None, JobTarget | None]:
    """Parse `checks` to `(checks, the target they imply)`."""
    checks_raw = merged.get("checks")
    checks: tuple[GateCheck, ...] | None = None
    inferred_target: JobTarget | None = None

    if checks_raw is not None:
        if not isinstance(checks_raw, list):
            raise ConfigError(f"{label}: 'checks' must be a list or null")
        if len(checks_raw) == 0:
            checks = None
        else:
            parsed_checks: list[GateCheck] = []
            check_kinds: set[GateCheckKind] = set()
            for ci, c in enumerate(checks_raw):
                if not isinstance(c, dict):
                    raise ConfigError(f"{label}: 'checks[{ci}]' must be a mapping")
                unknown_ck = set(c) - {
                    "pr_health",
                    "command",
                    "github_event",
                    "timeout_ms",
                }
                if unknown_ck:
                    raise ConfigError(
                        f"{label}: 'checks[{ci}]' has unknown key(s): {sorted(unknown_ck)}"
                    )
                present_kinds = [
                    k for k in ("pr_health", "command", "github_event") if k in c
                ]
                if len(present_kinds) != 1:
                    raise ConfigError(
                        f"{label}: 'checks[{ci}]' must have either 'pr_health', "
                        "'command' or 'github_event' (exactly one)"
                    )
                if "pr_health" in c:
                    check_kinds.add("pr_health")
                    parsed_checks.append(GateCheck(kind="pr_health"))
                elif "command" in c:
                    check_kinds.add("command")
                    cmd = c["command"]
                    if not isinstance(cmd, str) or not cmd:
                        raise ConfigError(
                            f"{label}: 'checks[{ci}].command' must be a non-empty string"
                        )
                    ct = c.get("timeout_ms", 120_000)
                    if not isinstance(ct, int) or isinstance(ct, bool) or ct <= 0:
                        raise ConfigError(
                            f"{label}: 'checks[{ci}].timeout_ms' must be a positive integer"
                        )
                    parsed_checks.append(
                        GateCheck(kind="command", command=cmd, timeout_ms=ct)
                    )
                else:
                    check_kinds.add("github_event")
                    parsed_checks.append(
                        _build_github_event_check(
                            c["github_event"], label, f"checks[{ci}]"
                        )
                    )

            if len(check_kinds) > 1:
                raise ConfigError(
                    f"{label}: 'checks' cannot mix {sorted(check_kinds)} kinds"
                )

            checks = tuple(parsed_checks)
            inferred_target = (
                "pr" if check_kinds <= {"pr_health", "github_event"} else "base"
            )
    return checks, inferred_target


def _require_checks(checks: tuple[GateCheck, ...] | None, label: str) -> None:
    if checks is None or len(checks) == 0:
        raise ConfigError(f"{label}: 'kind: gated' requires a non-empty 'checks' list")


def _reject_checks(checks: tuple[GateCheck, ...] | None, label: str) -> None:
    if checks is not None:
        raise ConfigError(
            f"{label}: 'checks' requires kind: gated "
            "(a job with checks is a gated workflow; add kind: gated)"
        )


def _resolve_trigger_event(
    trigger_event: GateCheck | None,
    *,
    kind: JobKind,
    checks: tuple[GateCheck, ...] | None,
    repo: Path,
    review_sugar: bool,
    label: str,
) -> GateCheck | None:
    """Reject an event trigger where it cannot run; load a gated `github_event` check onto it."""
    # -- event trigger (issue 075): where it cannot run ----------------------------------
    if trigger_event is not None:
        if kind == "pipeline":
            raise ConfigError(
                f"{label}: 'trigger.event' is not supported on kind: pipeline "
                "(one open run at a time)"
            )
        from herdr_routines.repos import default_repos_dir

        if repo == default_repos_dir():
            # No checkout to poll against: what `kind: review` loads with (`repo` is the
            # managed base dir), or a `repo:` someone pointed at it.
            spelled = (
                "on kind: review"
                if review_sugar
                else "on a job whose repo is the managed base dir"
            )
            raise ConfigError(
                f"{label}: 'trigger.event' is not supported {spelled} "
                "(no single checkout to poll against)"
            )
    # -- gated `github_event` sugar (issue 077) -----------------------------------------
    #
    # A gated job whose checks are all github_event already means "poll this and fire on
    # a matching event": load it onto `trigger.event`, the one mechanism, instead of
    # keeping a second poll path that writes the same watermark. The check stays on
    # `checks` so `validate`'s timeout budget still sees the poll; the tick skips the
    # cron path for such a job (the check is the gate).
    if kind == "gated" and checks:
        event_checks = [c for c in checks if c.kind == "github_event"]
        if event_checks:
            if trigger_event is not None:
                raise ConfigError(
                    f"{label}: 'trigger.event' cannot be combined with a "
                    "github_event check (both track last_seen_event_ids for the job)"
                )
            trigger_event = event_checks[0]
    return trigger_event


class _AuditFields(NamedTuple):
    audit: AuditSpec | None
    max_findings_per_dispatch: int
    ledger_retention_days: int
    adopt_baseline: bool


# kind: audit (issue 057 Phase A)
#
# An audit is a report-diff gate: it schedules an audit skill/command, parses the
# resulting findings manifest, and diffs against a ledger. Unlike a gated job its
# "gate" is the diff, not a checks list, and it always targets base.
def _build_audit_fields(
    merged: Mapping[str, object], raw_job: Mapping[str, object], label: str
) -> _AuditFields:
    if merged["workspace"] != "worktree":
        raise ConfigError(
            f"{label}: 'workspace' must be 'worktree' for kind: audit "
            "(the fix worker edits source; an audit never runs in a live checkout)"
        )
    target_raw_for_audit = merged.get("target")
    if target_raw_for_audit is not None and target_raw_for_audit != "base":
        raise ConfigError(f"{label}: 'target' must be 'base' for kind: audit")
    if "max_workers_per_tick" in raw_job:
        raise ConfigError(
            f"{label}: 'max_workers_per_tick' is not applicable to kind: audit "
            "(use 'max_findings_per_dispatch')"
        )

    audit_raw = merged["audit"]
    if audit_raw is None:
        raise ConfigError(f"{label}: kind: audit requires an 'audit' mapping")
    if not isinstance(audit_raw, dict):
        raise ConfigError(f"{label}: 'audit' must be a mapping")
    unknown_audit = set(audit_raw) - {"skill", "command", "timeout_ms"}
    if unknown_audit:
        raise ConfigError(
            f"{label}: 'audit' has unknown key(s): {sorted(unknown_audit)}"
        )
    audit_skill = audit_raw.get("skill")
    audit_command = audit_raw.get("command")
    if (audit_skill is None) == (audit_command is None):
        raise ConfigError(f"{label}: 'audit' requires exactly one of 'skill'/'command'")
    if audit_skill is not None and (
        not isinstance(audit_skill, str) or not audit_skill
    ):
        raise ConfigError(f"{label}: 'audit.skill' must be a non-empty string")
    if audit_command is not None and (
        not isinstance(audit_command, str) or not audit_command
    ):
        raise ConfigError(f"{label}: 'audit.command' must be a non-empty string")
    audit_timeout = audit_raw.get("timeout_ms", 1_800_000)
    if (
        not isinstance(audit_timeout, int)
        or isinstance(audit_timeout, bool)
        or audit_timeout <= 0
    ):
        raise ConfigError(f"{label}: 'audit.timeout_ms' must be a positive integer")
    return _AuditFields(
        audit=AuditSpec(
            skill=audit_skill, command=audit_command, timeout_ms=audit_timeout
        ),
        max_findings_per_dispatch=_int_field(
            merged, "max_findings_per_dispatch", label, positive=True
        ),
        ledger_retention_days=_int_field(
            merged, "ledger_retention_days", label, positive=True
        ),
        adopt_baseline=_bool_field(merged, "adopt_baseline", label),
    )


def _inert_audit_fields(
    merged: Mapping[str, object], raw_job: Mapping[str, object], label: str
) -> _AuditFields:
    if "audit" in raw_job:
        raise ConfigError(f"{label}: 'audit' requires kind: audit")
    # Inert outside kind: audit, so a malformed inherited value is not an error: store
    # the default.
    return _AuditFields(
        audit=None,
        max_findings_per_dispatch=_int_field(
            _JOB_DEFAULTS, "max_findings_per_dispatch", label, positive=True
        ),
        ledger_retention_days=_int_field(
            _JOB_DEFAULTS, "ledger_retention_days", label, positive=True
        ),
        adopt_baseline=_bool_field(_JOB_DEFAULTS, "adopt_baseline", label),
    )


def _build_review_select(
    merged: Mapping[str, object],
    raw_job: Mapping[str, object],
    label: str,
    reviews_my_prs: bool,
) -> tuple[tuple[ReviewSelectMode, ...] | None, bool]:
    """Resolve `(select, include_auto_branches)` for a job that reviews my open PRs."""
    select: tuple[ReviewSelectMode, ...] | None = None
    include_auto_branches = False
    if reviews_my_prs:
        select_raw = merged.get("select")
        if not isinstance(select_raw, list) or not select_raw:
            raise ConfigError(
                f"{label}: kind: review / pick: my_open_prs requires a non-empty "
                f"'select' list drawn from {sorted(VALID_REVIEW_SELECT)}"
            )
        # Only strings can be compared for duplicates; the loop below rejects anything
        # else by position (a nested list or mapping is unhashable, issue 087).
        all_strings = all(isinstance(mode, str) for mode in select_raw)
        if all_strings and len(set(select_raw)) != len(select_raw):
            raise ConfigError(f"{label}: 'select' must not contain duplicates")
        for si, mode in enumerate(select_raw):
            if not _is_choice(mode, VALID_REVIEW_SELECT):
                raise ConfigError(
                    f"{label}: 'select[{si}]' must be one of {sorted(VALID_REVIEW_SELECT)}"
                )
        select = tuple(select_raw)
        include_auto_branches = _bool_field(merged, "include_auto_branches", label)
    elif "select" in raw_job or "include_auto_branches" in raw_job:
        raise ConfigError(
            f"{label}: 'select'/'include_auto_branches' require kind: review "
            "or pick: my_open_prs"
        )
    return select, include_auto_branches


def _pipeline_run_limits(
    merged: Mapping[str, object],
    raw_job: Mapping[str, object],
    label: str,
    configured_catch_up_minutes: int,
) -> tuple[int, str | None, int | None]:
    """Resolve `(catch_up_minutes, prompt_file, deadline_ms)` for kind: pipeline."""
    if "workspace" in raw_job:
        raise ConfigError(
            f"{label}: 'workspace' is not applicable to kind: pipeline "
            "(the orchestrator owns its own worktree, created from the parent clone)"
        )
    if "catch_up_minutes" in raw_job:
        raise ConfigError(
            f"{label}: 'catch_up_minutes' is not applicable to kind: pipeline "
            f"(fixed at PIPELINE_CATCH_UP_MINUTES={PIPELINE_CATCH_UP_MINUTES} — "
            "enough to absorb ordinary same-night tick delay, not to fire late into "
            "the workday; remove the key)"
        )
    # Fixed per-kind value, independent of defaults.yaml's shared value.
    catch_up_minutes = PIPELINE_CATCH_UP_MINUTES

    prompt_file = merged["prompt_file"]
    if not isinstance(prompt_file, str) or not prompt_file:
        raise ConfigError(f"{label}: 'prompt_file' is required for kind: pipeline")

    deadline_ms = merged["deadline_ms"]
    if (
        not isinstance(deadline_ms, int)
        or isinstance(deadline_ms, bool)
        or deadline_ms <= 0
    ):
        raise ConfigError(
            f"{label}: 'deadline_ms' must be a positive integer for kind: pipeline"
        )
    return catch_up_minutes, prompt_file, deadline_ms


def _default_run_limits(
    merged: Mapping[str, object],
    raw_job: Mapping[str, object],
    label: str,
    configured_catch_up_minutes: int,
) -> tuple[int, str | None, int | None]:
    """Resolve `(catch_up_minutes, prompt_file, deadline_ms)` for every kind but pipeline."""
    catch_up_minutes = configured_catch_up_minutes

    deadline_ms = merged["deadline_ms"]
    if deadline_ms is not None and (
        not isinstance(deadline_ms, int)
        or isinstance(deadline_ms, bool)
        or deadline_ms <= 0
    ):
        raise ConfigError(f"{label}: 'deadline_ms' must be a positive integer or null")

    prompt_file = merged["prompt_file"]
    if prompt_file is not None and (
        not isinstance(prompt_file, str) or not prompt_file
    ):
        raise ConfigError(f"{label}: 'prompt_file' must be a non-empty string or null")
    return catch_up_minutes, prompt_file, deadline_ms


class _KindRules(NamedTuple):
    """The build steps that differ by job kind. `_build_job` runs them in a fixed order."""

    check_checks: Callable[[tuple[GateCheck, ...] | None, str], None]
    audit_fields: Callable[
        [Mapping[str, object], Mapping[str, object], str], _AuditFields
    ]
    run_limits: Callable[
        [Mapping[str, object], Mapping[str, object], str, int],
        tuple[int, str | None, int | None],
    ]


_KIND_RULES: Final[dict[JobKind, _KindRules]] = {
    "routine": _KindRules(_reject_checks, _inert_audit_fields, _default_run_limits),
    "gated": _KindRules(_require_checks, _inert_audit_fields, _default_run_limits),
    "audit": _KindRules(_reject_checks, _build_audit_fields, _default_run_limits),
    "pipeline": _KindRules(_reject_checks, _inert_audit_fields, _pipeline_run_limits),
}


def _build_target(
    merged: Mapping[str, object],
    label: str,
    *,
    kind: JobKind,
    inferred_target: JobTarget | None,
    review_sugar: bool,
    base: str,
) -> JobTarget | None:
    target_raw = merged.get("target")
    target: JobTarget | None = None
    if target_raw is not None:
        if not _is_choice(target_raw, VALID_TARGETS):
            raise ConfigError(f"{label}: 'target' must be 'pr' or 'base' or null")
        target = target_raw
        if inferred_target is not None and target != inferred_target:
            raise ConfigError(
                f"{label}: explicit 'target: {target}' does not match inferred "
                f"'target: {inferred_target}' from checks (not yet supported)"
            )

    if kind == "gated" and target is None:
        target = inferred_target

    # An audit always targets base: the fixes it dispatches are ordinary base-target
    # gated work, and the audit itself has no PR to gate on.
    if kind == "audit":
        target = "base"

    # A review job's target is always a PR, so only "pr" is accepted; the routine it loads
    # as has no `target` (its selector names the PR).
    if review_sugar:
        if target is not None and target != "pr":
            raise ConfigError(
                f"{label}: 'target' must be absent or 'pr' for kind: review"
            )
        target = None

    if target == "base" and kind == "gated" and not base:
        raise ConfigError(
            f"{label}: 'base' must be a non-empty string when target is 'base'"
        )
    return target


# retry_attempts / retry_on (issue 008, reworked in issue 088)
#
# Per-job only — NOT inheritable via defaults.yaml (same precedent as kind/checks
# in issue 049). retry_attempts is bounded 0..3 to prevent unbounded backlogs.
# `raw_job` distinguishes "key absent" (derive a default) from "explicit value",
# which the merged defaults dict cannot do.
def _build_retry(
    merged: Mapping[str, object],
    raw_job: Mapping[str, object],
    label: str,
    *,
    pick: TargetSelector | None,
) -> tuple[int, tuple[str, ...] | None]:
    """Resolve `(retry_attempts, retry_on)`."""
    multi_target = pick in MULTI_TARGET_SELECTORS
    if "retry_attempts" in raw_job:
        retry_attempts = merged["retry_attempts"]
        if not isinstance(retry_attempts, int) or isinstance(retry_attempts, bool):
            raise ConfigError(f"{label}: 'retry_attempts' must be an integer")
        if retry_attempts < 0 or retry_attempts > 3:
            raise ConfigError(
                f"{label}: 'retry_attempts' must be between 0 and 3 (inclusive)"
            )
        if multi_target and retry_attempts > 0:
            raise ConfigError(
                f"{label}: explicit 'retry_attempts' > 0 is not supported for a "
                "multi-target selector — a retry could double-post a review"
            )
    else:
        # A retry could post a second review of the same target. Multi-target jobs
        # therefore default to one attempt, while every other kind gets one retry.
        retry_attempts = 0 if multi_target else DEFAULT_RETRY_ATTEMPTS

    if "retry_on" in raw_job:
        retry_on_raw = merged["retry_on"]
        retry_on: tuple[str, ...] | None = None
        if retry_on_raw is not None:
            if not isinstance(retry_on_raw, list):
                raise ConfigError(
                    f"{label}: 'retry_on' must be null or a list of strings"
                )
            for ri, reason in enumerate(retry_on_raw):
                if not isinstance(reason, str) or not reason:
                    raise ConfigError(
                        f"{label}: 'retry_on[{ri}]' must be a non-empty string"
                    )
                if reason not in VALID_RETRY_REASONS:
                    raise ConfigError(
                        f"{label}: 'retry_on' contains unknown reason {reason!r} — "
                        f"valid reasons: {sorted(VALID_RETRY_REASONS)}"
                    )
            retry_on = tuple(retry_on_raw) if retry_on_raw else None
    else:
        retry_on = (
            tuple(sorted(PRE_AGENT_RETRY_REASONS)) if retry_attempts > 0 else None
        )

    # retry_attempts > 0 with an explicit empty/null retry_on is a hard error
    if retry_attempts > 0 and "retry_on" in raw_job and not retry_on:
        raise ConfigError(
            f"{label}: 'retry_attempts' requires non-empty 'retry_on' — "
            "declare which reasons are retry-eligible"
        )
    # retry_on non-empty with retry_attempts == 0 is allowed but inert
    if retry_on and retry_attempts == 0:
        warnings.warn(
            f"{label}: 'retry_on' is set but 'retry_attempts' is 0 — "
            "retry_on is inert (no retries will occur)",
            stacklevel=3,
        )
    return retry_attempts, retry_on


# verify (issue 071)
#
# Like the kind rules above, an explicit per-job `verify` on a kind that never reaches
# `execute_run` is rejected, while an inherited one is kept aside as `ignored_verify`
# (a shared defaults.yaml must not invalidate every gated/audit job). `kind: review`
# fixes it: the review's post-condition is not the job's to choose.
def _build_verify(
    merged: Mapping[str, object],
    raw_job: Mapping[str, object],
    label: str,
    *,
    kind: JobKind,
    review_sugar: bool,
) -> tuple[tuple[VerifyGate, ...], tuple[VerifyGate, ...]]:
    """Resolve `(verify, ignored_verify)`."""
    if review_sugar and "verify" in raw_job:
        raise ConfigError(
            f"{label}: 'verify' is fixed by kind: review (it is "
            "[review_posted]); use kind: routine with pick: my_open_prs to choose gates"
        )
    verify_raw = ["review_posted"] if review_sugar else merged["verify"]
    verify: tuple[VerifyGate, ...] = ()
    if verify_raw is not None:
        if not isinstance(verify_raw, list):
            raise ConfigError(f"{label}: 'verify' must be null or a list of gate names")
        for gate in verify_raw:
            if not _is_choice(gate, VALID_VERIFY_GATES):
                raise ConfigError(
                    f"{label}: 'verify' contains unknown gate {gate!r} — "
                    f"valid gates: "
                    f"{sorted(VALID_VERIFY_GATES - FIX_WORKER_VERIFY_GATES)}"
                )
            if gate in FIX_WORKER_VERIFY_GATES:
                raise ConfigError(
                    f"{label}: 'verify' cannot list {gate!r} — the gated fix-worker "
                    f"path runs it itself (issue 070); a routine has no worktree or "
                    f"dispatch head to check"
                )
        if len(set(verify_raw)) != len(verify_raw):
            raise ConfigError(f"{label}: 'verify' lists a gate more than once")
        verify = tuple(verify_raw)
    ignored_verify: tuple[VerifyGate, ...] = ()
    if kind != "routine" and verify:
        if "verify" in raw_job:
            raise ConfigError(
                f"{label}: 'verify' is only supported on kind: routine "
                f"(kind: {kind} does not run post-run gates yet, issue 071)"
            )
        ignored_verify, verify = verify, ()
    return verify, ignored_verify


# pick (issue 073)
# Same rule as `verify`: explicit on a kind that never reaches the routine dispatch is
# an error, inherited is kept aside as `ignored_pick` for `validate` to report.
def _build_pick(
    merged: Mapping[str, object],
    raw_job: Mapping[str, object],
    label: str,
    *,
    kind: JobKind,
    review_sugar: bool,
) -> tuple[TargetSelector | None, TargetSelector | None]:
    """Resolve `(pick, ignored_pick)`."""
    if review_sugar and "pick" in raw_job:
        raise ConfigError(
            f"{label}: 'pick' is fixed by kind: review (it is my_open_prs); "
            "use kind: routine with pick: my_open_prs"
        )
    pick_raw = "my_open_prs" if review_sugar else merged["pick"]
    pick: TargetSelector | None = None
    if pick_raw is not None:
        if not _is_choice(pick_raw, VALID_TARGET_SELECTORS):
            raise ConfigError(
                f"{label}: 'pick' must be null or a known selector, got {pick_raw!r} — "
                f"valid selectors: {sorted(VALID_TARGET_SELECTORS)}"
            )
        pick = pick_raw
    ignored_pick: TargetSelector | None = None
    if kind != "routine" and pick is not None:
        if "pick" in raw_job:
            raise ConfigError(
                f"{label}: 'pick' is only supported on kind: routine "
                f"(kind: {kind} does not run a target selector, issue 073)"
            )
        ignored_pick, pick = pick, None
    return pick, ignored_pick


def _build_pick_skip_labels(
    merged: Mapping[str, object],
    raw_job: Mapping[str, object],
    label: str,
    pick: TargetSelector | None,
) -> tuple[str, ...]:
    """Resolve `pick_skip_labels` (issue 101): label names that exempt a PR.

    Only `pick: oldest_unreviewed_pr` runs the filter, so an explicit value with any other
    resolved pick (a `null` pick, the `my_open_prs` selector, `kind: review`'s sugar, or a
    non-routine kind whose inherited pick is ignored) is a config error rather than a key
    that silently does nothing. An empty list is accepted with that pick and means "skip
    nothing"."""
    if "pick_skip_labels" not in raw_job:
        return ()
    if pick != "oldest_unreviewed_pr":
        raise ConfigError(
            f"{label}: 'pick_skip_labels' requires pick: oldest_unreviewed_pr, "
            f"got {pick!r}"
        )
    raw = merged.get("pick_skip_labels")
    if not isinstance(raw, list):
        raise ConfigError(
            f"{label}: 'pick_skip_labels' must be a list of non-empty label names, "
            f"got {raw!r}"
        )
    for index, name in enumerate(raw):
        if not isinstance(name, str) or not name:
            raise ConfigError(
                f"{label}: 'pick_skip_labels[{index}]' must be a non-empty string, "
                f"got {name!r}"
            )
    return tuple(raw)


def _build_job(
    raw_job: Mapping[str, object],
    defaults: Mapping[str, object],
    *,
    index: int,
    label_prefix: str | None = None,
) -> Job:
    unknown = set(raw_job) - _JOB_ALLOWED_KEYS
    if unknown:
        prefix = label_prefix or f"jobs[{index}]"
        raise ConfigError(f"{prefix}: unknown key(s): {sorted(unknown)}")

    missing = _JOB_REQUIRED_KEYS - set(raw_job)
    if missing:
        prefix = label_prefix or f"jobs[{index}]"
        raise ConfigError(f"{prefix}: missing required key(s): {sorted(missing)}")

    merged: dict[str, object] = {**_JOB_DEFAULTS, **defaults, **raw_job}
    name = merged["name"]
    if label_prefix:
        label = f"{label_prefix} ({name!r})" if isinstance(name, str) else label_prefix
    else:
        label = (
            f"jobs[{index}] ({name!r})" if isinstance(name, str) else f"jobs[{index}]"
        )

    if not isinstance(name, str) or not NAME_RE.match(name):
        raise ConfigError(
            f"{label}: 'name' must match {NAME_RE.pattern} (max 24 chars, "
            "since the live agent name is 'rt-<name>' and Herdr caps names at 32)"
        )

    cron, trigger_event, request = _build_trigger(raw_job, label)

    # kind is read here (not only where its rules live below) because a
    # `kind: review` job has no single checkout: it derives `repo` from the managed
    # base dir and never calls `ensure_repo`, so the repo/repository machinery must be
    # bypassed before it runs.
    if not _is_choice(merged["kind"], ACCEPTED_KIND_VALUES):
        raise ConfigError(
            f"{label}: 'kind' must be one of {sorted(ACCEPTED_KIND_VALUES)}"
        )
    review_sugar = merged["kind"] == REVIEW_SUGAR_KIND

    repo, repository = _build_repo(merged, raw_job, label, name, review_sugar)

    declared_workspace = merged["workspace"]
    if not _is_choice(declared_workspace, VALID_WORKSPACE_MODES):
        raise ConfigError(
            f"{label}: 'workspace' must be one of {sorted(VALID_WORKSPACE_MODES)}"
        )
    workspace = declared_workspace
    if review_sugar:
        # Whatever defaults.yaml says: each review closes its own pane, as the review-only
        # dispatch always did, and the agent runs in the target's own worktree anyway.
        workspace = "worktree"

    agent_kind = merged["agent_kind"]
    if not _is_choice(agent_kind, VALID_AGENT_KINDS):
        raise ConfigError(
            f"{label}: 'agent_kind' must be one of {sorted(VALID_AGENT_KINDS)}"
        )

    on_missed = merged["on_missed"]
    if not _is_choice(on_missed, VALID_ON_MISSED):
        raise ConfigError(
            f"{label}: 'on_missed' must be one of {sorted(VALID_ON_MISSED)}"
        )

    notify_policy = merged["notify_policy"]
    if not _is_choice(notify_policy, VALID_NOTIFY_POLICIES):
        raise ConfigError(
            f"{label}: 'notify_policy' must be one of {sorted(VALID_NOTIFY_POLICIES)}"
        )

    timeout_ms = _int_field(merged, "timeout_ms", label, positive=True)
    start_timeout_ms = _int_field(merged, "start_timeout_ms", label, positive=True)
    configured_catch_up_minutes = _int_field(
        merged, "catch_up_minutes", label, positive=False
    )

    enabled = merged["enabled"]
    if not isinstance(enabled, bool):
        raise ConfigError(f"{label}: 'enabled' must be a boolean")

    model, fallback_model = _build_models(merged, raw_job, label, agent_kind)
    prompt = _build_prompt(merged, label, name, review_sugar)

    timezone = merged["timezone"]
    if not isinstance(timezone, str):
        raise ConfigError(f"{label}: 'timezone' must be a string")
    try:
        ZoneInfo(timezone)
    except (ZoneInfoNotFoundError, ValueError) as e:
        # ValueError is what ZoneInfo raises for a malformed key: an empty string, an
        # absolute path, or one that climbs with `..`.
        raise ConfigError(
            f"{label}: 'timezone' is not a valid IANA zone: {timezone!r}"
        ) from e

    base = merged["base"]
    if not isinstance(base, str):
        raise ConfigError(f"{label}: 'base' must be a string")

    failure_markers = _build_failure_markers(merged, label)

    # -- Unified gate model: checks / target / max_workers / max_attempts -----------
    checks, inferred_target = _build_checks(merged, label)
    max_workers_per_tick = _int_field(
        merged, "max_workers_per_tick", label, positive=True
    )
    max_attempts_per_target = _int_field(
        merged, "max_attempts_per_target", label, positive=True
    )

    # -- kind (issue 049: kind is the exhaustive single dispatch key) ----------------
    #
    # Rules key off `raw_job`, never the merged value: a shared `defaults.yaml` (e.g. the
    # live Pi's `workspace: worktree` + `catch_up_minutes: 120`) must not retroactively
    # invalidate every pipeline job — only an *explicit* per-job setting is rejected.

    # `kind: review` is sugar (issue 076): from here on the job is a routine, and
    # `review_sugar` marks the few places that still need to know it was spelled that way.
    kind: JobKind
    if review_sugar:
        kind = "routine"
    else:
        declared_kind = merged["kind"]
        if not _is_choice(declared_kind, VALID_JOB_KINDS):
            raise ConfigError(
                f"{label}: 'kind' must be one of {sorted(ACCEPTED_KIND_VALUES)}"
            )
        kind = declared_kind

    # The steps that differ by kind come from one table; they run in this fixed order.
    rules = _KIND_RULES[kind]
    rules.check_checks(checks, label)

    trigger_event = _resolve_trigger_event(
        trigger_event,
        kind=kind,
        checks=checks,
        repo=repo,
        review_sugar=review_sugar,
        label=label,
    )

    fix_prompt = merged.get("fix_prompt", "")
    if not isinstance(fix_prompt, str):
        raise ConfigError(f"{label}: 'fix_prompt' must be a string")
    fix_prompt = fix_prompt or None

    audit_fields = rules.audit_fields(merged, raw_job, label)

    # -- pick: my_open_prs (issues 055, 076) ---------------------------------------------
    reviews_my_prs = review_sugar or merged["pick"] == "my_open_prs"
    select, include_auto_branches = _build_review_select(
        merged, raw_job, label, reviews_my_prs
    )

    # A review that landed is never redone, and a review that failed to land is a miss to
    # report, not to retry — so the budget is 1 unless the job explicitly asks otherwise.
    if reviews_my_prs and "max_attempts_per_target" not in raw_job:
        max_attempts_per_target = 1

    # How many targets one run acts on (issue 076). A `kind: review` job has always spelled
    # this `max_workers_per_tick`, so that is where the sugar reads it from.
    if review_sugar:
        if "max_targets_per_run" in raw_job:
            raise ConfigError(
                f"{label}: 'max_targets_per_run' is not applicable to kind: review "
                "(its cap is 'max_workers_per_tick')"
            )
        max_targets_per_run = max_workers_per_tick
    else:
        max_targets_per_run = _int_field(
            merged, "max_targets_per_run", label, positive=True
        )

    catch_up_minutes, prompt_file, deadline_ms = rules.run_limits(
        merged, raw_job, label, configured_catch_up_minutes
    )

    target = _build_target(
        merged,
        label,
        kind=kind,
        inferred_target=inferred_target,
        review_sugar=review_sugar,
        base=base,
    )

    # -- tmp_hygiene (issue 027) ---------------------------------------------------
    # Validated per job so a bad value fails the job's own file, but only the
    # defaults-level value is read (`RoutinesConfig.tmp_hygiene`): the reap runs once
    # per tick, not once per job.
    tmp_hygiene_raw = merged.get("tmp_hygiene")
    tmp_hygiene = (
        _build_tmp_hygiene(tmp_hygiene_raw, label)
        if tmp_hygiene_raw is not None
        else None
    )

    verify, ignored_verify = _build_verify(
        merged, raw_job, label, kind=kind, review_sugar=review_sugar
    )
    pick, ignored_pick = _build_pick(
        merged, raw_job, label, kind=kind, review_sugar=review_sugar
    )
    pick_skip_labels = _build_pick_skip_labels(merged, raw_job, label, pick)
    # Resolve retries only after `pick`, so a multi-target selector can veto the default.
    retry_attempts, retry_on = _build_retry(merged, raw_job, label, pick=pick)

    # Several targets need a selector that can return several (issue 076).
    if max_targets_per_run > 1 and pick not in MULTI_TARGET_SELECTORS:
        raise ConfigError(
            f"{label}: 'max_targets_per_run' above 1 needs a multi-target selector "
            f"({sorted(MULTI_TARGET_SELECTORS)}) under 'pick'"
        )

    return Job(
        name=name,
        enabled=enabled,
        cron=cron,
        trigger_event=trigger_event,
        request=request,
        repo=repo,
        workspace=workspace,
        base=base,
        agent_kind=agent_kind,
        model=model,
        fallback_model=fallback_model,
        prompt=prompt,
        timeout_ms=timeout_ms,
        start_timeout_ms=start_timeout_ms,
        catch_up_minutes=catch_up_minutes,
        timezone=timezone,
        on_missed=on_missed,
        notify_policy=notify_policy,
        repository=repository,
        failure_markers=failure_markers,
        checks=checks,
        target=target,
        max_workers_per_tick=max_workers_per_tick,
        max_targets_per_run=max_targets_per_run,
        max_attempts_per_target=max_attempts_per_target,
        kind=kind,
        prompt_file=prompt_file,
        deadline_ms=deadline_ms,
        tmp_hygiene=tmp_hygiene,
        retry_attempts=retry_attempts,
        retry_on=retry_on,
        audit=audit_fields.audit,
        max_findings_per_dispatch=audit_fields.max_findings_per_dispatch,
        ledger_retention_days=audit_fields.ledger_retention_days,
        adopt_baseline=audit_fields.adopt_baseline,
        fix_prompt=fix_prompt,
        select=select,
        include_auto_branches=include_auto_branches,
        verify=verify,
        ignored_verify=ignored_verify,
        pick=pick,
        ignored_pick=ignored_pick,
        pick_skip_labels=pick_skip_labels,
    )
