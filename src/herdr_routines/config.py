"""The job types: what a loaded config is made of.

`config_file` builds these from YAML. This module imports no parser, so a module that only
needs a `Job` does not load one.
"""

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, TypedDict

from herdr_routines.github import ReviewSelectMode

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


WorkspaceMode = Literal["worktree", "root"]
OnMissed = Literal["log", "notify"]

# Per-job notification policy (issue 009). Governs the terminal-state `_notify()` calls
# in tick.py — not `on_missed`, which is its own pre-existing opt-in and stays orthogonal
# (see tick.py's `_notify_gate` docstring for the full four-tier semantics). "terminal"
# is the default: it reproduces pre-issue-009 behavior exactly (one notification per
# run's terminal outcome — done or failed — never a mid-run progress ping), which is
# what "defaulting to a single terminal-state notification" in the issue's acceptance
# criteria requires. "always" > "terminal" > "on-finding" > "on-failure" is a strict
# hierarchy, each a subset of the last.
NotifyPolicy = Literal["always", "terminal", "on-finding", "on-failure"]

# Single dispatch key (issue 049). "routine" (default) = plain unconditional execute_run;
# "gated" = gate checks + fix dispatch (_process_gated_job); "pipeline" = detached
# systemd-run launch (_process_pipeline_job); "audit" = report-diff gate job (issue 057):
# schedule an audit skill, parse its findings manifest, diff against the ledger, and
# dispatch fixes only for new/regressed findings. Gate mode is no longer an orthogonal axis:
# (the old `checks is not None` discriminator); kind is the exhaustive SSOT.
JobKind = Literal["routine", "gated", "pipeline", "audit"]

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

# Target selectors a routine job can name under `pick:` (issue 073): code chooses what the
# run acts on before any agent starts. Same arrangement as the verify gates: the registry
# lives in target_selectors.py (which imports Job), the closed name set lives here. The key
# is `pick`, not `selector`, so it cannot be misread as `kind: review`'s `select:` list or
# the gated kind's `target: pr|base`.
TargetSelector = Literal["oldest_unreviewed_pr", "my_open_prs"]
# The selectors that may return several targets (issue 076). Only they accept
# `max_targets_per_run` above 1, and `select:` / `include_auto_branches:` configure them.
MULTI_TARGET_SELECTORS: frozenset[TargetSelector] = frozenset({"my_open_prs"})

# Closed set of known terminal RunOutcome.reason values eligible for retry.
# Derived from runner.py + tick.py failure sites. Unknown strings in retry_on
# raise `config_file.ConfigError` to catch typos and drift as new reasons are added.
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


JobTarget = Literal["pr", "base"]


DEFAULT_TMP_DIR = "/tmp"
DEFAULT_MAX_AGE_S = 3600

# Retention defaults (issue 021). Rotation is OFF by default: the mechanism ships so an
# operator can turn it on when the day comes, not so it runs on day one. The prune window
# is generous on purpose — it only ever applies to an explicit `prune reports --yes`.
DEFAULT_REPORTS_MAX_AGE_DAYS = 90

# The GitHub logins whose review feedback an unattended agent may act on when
# `trusted_review_authors:` is absent. Copilot's PR reviewer posts as this login (a `Bot`
# whose `authorAssociation` is `NONE`, so the login is the only usable signal). The
# authenticated `gh` user is always added on top at runtime
# (`github.TrustedAuthors.of`), so it is never listed here.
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
    """The validated keys of a `github_event.match` mapping (`config_file.VALID_GITHUB_EVENT_MATCH_KEYS`)."""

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
    # against `config_file.VALID_GITHUB_EVENT_MATCH_KEYS`. `timeout_ms` bounds one poll.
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
    """A `Job` lacks a field its `kind` requires. `config_file.load_config` rejects such a job, so this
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
    # no report (docs/failure-reaping.md §3.2). None = agent_run.DEFAULT_FAILURE_MARKERS.
    failure_markers: tuple[str, ...] | None = None
    # Model tried once more when the primary one hits its quota wall: a routine job's second
    # run (routine_flow), or a gated or audit job's second agent
    # (agent_run.run_agent_with_fallback). None = no second attempt. Usually set under
    # `defaults:` so every job sharing a provider's free-tier pool shares one fallback provider.
    fallback_model: str | None = None
    # The `fallback_model` inherited from defaults.yaml that this job's agent_kind cannot
    # select, kept so `validate` can say so.
    ignored_fallback_model: str | None = None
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
    # Prompt source file, read by the pipeline launcher script (not by `config_file.load_config`).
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
    ``jobs.yaml``).  Callers should pass it straight to :func:`config_file.load_config`
    which auto-detects the shape.

    The middle entry is forethought for the optional plugin manifest described in
    docs/plan-v1.md §8.4 — it costs nothing now and keeps that door open later.
    """
    plugin_dir = os.environ.get("HERDR_PLUGIN_CONFIG_DIR")
    if plugin_dir:
        return Path(plugin_dir) / "jobs.d"
    return Path.home() / ".config" / "herdr-routines" / "jobs.d"
