"""Thin typed wrapper over the `herdr` CLI. The only module in this package that shells out.

Every call goes through the injected `CommandRunner`, which is the seam `test_herdr.py` fakes
(see docs/plan-v1.md §7 tier 2); `runner.py` in turn tests against a faked `HerdrClient`. Nothing
here parses stdout beyond JSON — IDs are always read from the response, never predicted, per
Herdr's own SKILL.md guidance.
"""

import json
import logging
import os
import re
import shutil
import subprocess
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Final, Literal, Protocol, TypedDict, TypeIs, get_args

from herdr_routines.config import (
    AGENT_MODEL_FLAGS,
    OPENCODE_KIND,
    split_provider_model,
)

HERDR_BIN = "herdr"

# opencode's installer puts the binary here, which is on no systemd unit's PATH
# (herdr-routines.service, herdr-telegram.service): only a pane's login shell had it.
OPENCODE_FALLBACK_BIN = Path.home() / ".opencode" / "bin" / "opencode"

# Budget for one `opencode api` call. It auto-starts the background service when stopped
# (verified 2026-11-24), which takes a few seconds.
OPENCODE_API_TIMEOUT_S = 60.0

# Budget for one `opencode models` listing.
OPENCODE_MODELS_TIMEOUT_S = 60


def opencode_bin() -> str:
    """The opencode executable: PATH first, then opencode's own install dir. Raises OSError
    when neither exists, which every `agent_start` caller already maps to
    `agent_start_failed`."""
    found = shutil.which("opencode")
    if found:
        return found
    if OPENCODE_FALLBACK_BIN.is_file():
        return str(OPENCODE_FALLBACK_BIN)
    raise OSError(f"opencode not found on PATH or at {OPENCODE_FALLBACK_BIN}")


# opencode 2 opens a one-time "What's new in <version>" dialog on the first launch after an
# upgrade. It swallows typed input until dismissed, while herdr reports the agent `idle` with
# `interactive_ready: true`, so a job's first prompt is typed into the dialog and lost (issue
# 089, reproduced live on 2.1.4: the prompt vanished, nothing was sent, the status stayed
# `idle`). opencode shows it only when the running version is newer than `seen` in this
# file (and that release has highlights), and records `seen` the moment it shows it. So
# writing `seen` first is enough. `latest` is the release channel's directory: the TUI wrote
# it on an empty state dir on the laptop, and the Pi has the same layout.
OPENCODE_CHANNEL_DIR = "latest"

# `opencode --version` prints `opencode v2.1.4`. opencode itself only compares plain
# `X.Y.Z` versions (a prerelease never shows the dialog), so anything else is not matched.
_OPENCODE_VERSION = re.compile(r"(?<![\w.])v?(\d+\.\d+\.\d+)(?![\w.-])")


def opencode_highlights_path() -> Path:
    state_home = os.environ.get("XDG_STATE_HOME")
    base = Path(state_home) if state_home else Path.home() / ".local" / "state"
    return base / "opencode" / OPENCODE_CHANNEL_DIR / "tui" / "highlights.json"


def _version_key(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in version.split("."))


def mark_opencode_highlights_seen(version: str) -> bool:
    """Records `version` as the release whose highlights were seen, unless the file already
    says that version or a newer one. Other keys in the file are kept; a missing or corrupt
    file is replaced. Returns True when it wrote. OSError propagates."""
    path = opencode_highlights_path()
    try:
        state = json.loads(path.read_text())
    except FileNotFoundError, ValueError:
        state = {}
    if not isinstance(state, dict):
        state = {}
    seen = state.get("seen")
    if (
        isinstance(seen, str)
        and re.fullmatch(r"\d+\.\d+\.\d+", seen)
        and _version_key(seen) >= _version_key(version)
    ):
        return False
    state["seen"] = version
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(state))
    tmp.replace(path)
    return True


def list_opencode_models(runner: CommandRunner | None = None) -> set[str]:
    """Every `provider/model` id `opencode models` lists on this host. Raises
    `RuntimeError` if the listing cannot be produced (binary missing, non-zero exit,
    timeout) — the caller must treat that as "unverifiable", not as "all present"."""
    run = runner or _subprocess_runner
    try:
        exit_code, stdout, stderr = run(
            [opencode_bin(), "models"], timeout_s=OPENCODE_MODELS_TIMEOUT_S
        )
    except OSError as e:
        raise RuntimeError(f"opencode models: {e}") from e
    if exit_code != 0:
        raise RuntimeError(f"opencode models exited {exit_code}: {stderr.strip()}")
    return {line.strip() for line in stdout.splitlines() if line.strip()}


def opencode_session_create_args(model: str, directory: str) -> list[str]:
    """The `opencode api` args that create a session on `model` (`provider/model`) in
    `directory`. The one definition of the request body: `HerdrClient` runs it and
    `runner.build_dry_run_argv` prints it."""
    provider, model_id = split_provider_model(model)
    body = {
        "model": {"providerID": provider, "id": model_id},
        "location": {"directory": directory},
    }
    return ["session.create", "-d", json.dumps(body)]


log = logging.getLogger(__name__)

# How long agent_prompt_wait_with_watchdog waits between visible-screen polls while the
# `herdr agent prompt --wait` child runs. Sparse on purpose (see the phase-2 spec's
# poll-amplification risk): ~120 reads over a 60-min run, capped to 1–2 in the wedge case
# by the early exit on marker match.
PROMPT_WATCHDOG_POLL_S = 30.0

# Wrapper grace on top of timeout_ms before the watchdog declares the child hung — mirrors
# the blocking agent_prompt_wait's `timeout_ms / 1000 + 30` subprocess timeout exactly, so
# the no-marker worst case is bit-for-bit today's behavior.
PROMPT_WAIT_GRACE_S = 30.0

# Budget for a plain request/response herdr call (create a tab/workspace, `agent get`,
# notification). A healthy server answers in well under a second; this only has to turn a
# wedged one (socket accepted, never answered) into a HerdrCliError instead of a dispatch
# that holds its job lock (and a tick that never ends) until the systemd unit's
# TimeoutStartSec — hours of silently skipped runs of that job.
DEFAULT_CALL_TIMEOUT_S = 30.0

# `worktree create` runs a `git worktree add` plus a full checkout, which can take minutes on
# a big repo; still far below the unit timeout.
WORKTREE_CREATE_TIMEOUT_S = 300.0

# TERM → wait this long → KILL, when terminating a wedged prompt child.
WATCHDOG_KILL_GRACE_S = 5.0

# Settle states `agent get`/`agent prompt --wait` can report. Confirmed empirically against
# herdr 0.8.2 (see docs/plan-v1.md step 5): a never-focused pane settles to "idle", not the
# "done" that SKILL.md's seen/unseen distinction predicted — so both map to success below.
# Mirrors the closed `AgentStatus` enum in tests/fixtures/api-schema.json; `AGENT_STATUSES`
# derives the membership check from this Literal, so it stays the one definition.
AgentStatus = Literal["idle", "done", "working", "blocked", "unknown"]
AGENT_STATUSES: Final[frozenset[AgentStatus]] = frozenset(get_args(AgentStatus))

AGENT_STATUS_IDLE: Final[AgentStatus] = "idle"
AGENT_STATUS_DONE: Final[AgentStatus] = "done"
AGENT_STATUS_WORKING: Final[AgentStatus] = "working"
AGENT_STATUS_BLOCKED: Final[AgentStatus] = "blocked"
AGENT_STATUS_UNKNOWN: Final[AgentStatus] = "unknown"

# The only status that self-clears without outside intervention: an actively-working agent
# will transition on its own once it settles. idle/done are already settled. "blocked" and
# "unknown" are sticky under an unattended cron job — nothing in herdr-routines answers a
# blocked agent's prompt or resolves an unknown state — so treating them as "live" would just
# move the skip-forever bug (permanently registered, never re-evaluated) rather than fix it.
# See tick.py's _live_agent_exists.
LIVE_AGENT_STATUSES: Final[frozenset[AgentStatus]] = frozenset({AGENT_STATUS_WORKING})

# Statuses safe to reap when reusing a recurring job's agent name. Only idle/done are
# provably settled and will never need human follow-up; blocked (waiting on approval,
# answerable from bed via herdr-push per plan-v1 §2) and unknown must never be reaped.
SETTLED_AGENT_STATUSES: Final[frozenset[AgentStatus]] = frozenset(
    {AGENT_STATUS_IDLE, AGENT_STATUS_DONE}
)

# The "sticky under cron" statuses (issue 051): a prior run that ended blocked/unknown and
# whose agent is still registered holds the recurring name hostage — `agent start` then
# fails `agent_name_taken` every subsequent run. The pre-start reap deliberately leaves
# these alone (evidence pane, issue 033), so one is only force-closed on an actual
# name collision: for a job, the prior run is then recorded failed and its tail is on disk.
# A pipeline stage saves no tail, and the holder is an earlier attempt at the same run.
# Closing is still right: only `blocked` and `unknown` agents are closed, and starting one
# run twice by hand is not protected.
STICKY_AGENT_STATUSES: Final[frozenset[AgentStatus]] = frozenset(
    {AGENT_STATUS_BLOCKED, AGENT_STATUS_UNKNOWN}
)


@dataclass(frozen=True, slots=True)
class WorktreeInfo:
    """What `herdr worktree create` reports back: where the new worktree landed, which
    branch it was branched onto, and the root pane herdr opened for it. `path` and
    `branch` are what the pipeline launcher used to scrape out of the CLI's stdout with
    `jq` (orchestrator-prompt.md's Prerequisite 2) — they are unreachable through
    `worktree_create`, which reads only the pane id."""

    path: str
    branch: str
    root_pane_id: str


class AgentEntry(TypedDict, total=False):
    """One `herdr agent list` entry, reduced to the keys this module reads. A key is present
    only when herdr sent it with the expected type; `agent_status` is None when herdr sent a
    string outside its schema (see `_parse_status`)."""

    name: str
    agent_status: AgentStatus | None
    pane_id: str
    workspace_id: str


class WorkspaceWorktree(TypedDict, total=False):
    checkout_path: str


class WorkspaceEntry(TypedDict, total=False):
    """One `herdr workspace list` entry, reduced to the keys the locate-or-create lookup
    reads. `worktree` is absent for a workspace whose cwd is not a checkout."""

    workspace_id: str
    label: str
    worktree: WorkspaceWorktree


class HerdrCliError(Exception):
    """A `herdr` invocation exited non-zero. Carries the parsed JSON error body when there was
    one (exit 1, server error) vs. plain stderr text (exit 2, syntax error)."""

    def __init__(
        self,
        message: str,
        *,
        exit_code: int,
        error_body: dict[str, object] | None = None,
    ):
        super().__init__(message)
        self.exit_code = exit_code
        self.error_body = error_body


class OpencodeJobsUnsupported(HerdrCliError):
    """This opencode has no `experimental.job.list` (issue 094): its background work
    cannot be read, so callers fall back to trusting the settle."""


class PromptWatchdogKilled(HerdrCliError):
    """Raised by agent_prompt_wait_with_watchdog when the failure-marker watchdog confirmed a
    match and the delivered-but-wedged prompt child was terminated early. Carries the matched
    marker and the final visible-screen text so callers can persist the diagnostic tail
    without re-reading a pane they are about to close. Constructed with no error_body on
    purpose: `_is_retryable_prompt_error` requires a dict body, so a killed delivery is
    structurally barred from the resend whitelist — one delivery, one terminal record."""

    def __init__(self, message: str, *, marker: str, screen_text: str) -> None:
        super().__init__(message, exit_code=1)
        self.marker = marker
        self.screen_text = screen_text


class CommandRunner(Protocol):
    """The seam tier-2 tests fake: anything that can run an argv and return (exit_code, stdout,
    stderr). `HerdrClient` depends only on this, never on `subprocess` directly."""

    def __call__(
        self, argv: list[str], *, timeout_s: float | None
    ) -> tuple[int, str, str]: ...


def _timeout_text(value: bytes | str | None) -> str:
    """`TimeoutExpired.stdout/.stderr` are raw bytes on POSIX even under `text=True`
    (they come from `communicate()` before decoding); keep them rather than dropping."""
    if value is None:
        return ""
    return value if isinstance(value, str) else value.decode(errors="replace")


def _subprocess_runner(
    argv: list[str], *, timeout_s: float | None
) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            argv, capture_output=True, text=True, timeout=timeout_s, check=False
        )
    except subprocess.TimeoutExpired as e:
        return (
            124,
            _timeout_text(e.stdout),
            _timeout_text(e.stderr),
        )  # conventional timeout exit code; not one `herdr` itself uses
    return proc.returncode, proc.stdout, proc.stderr


class WatchdogProcess(Protocol):
    """The Popen lifecycle surface the watchdog wait loop needs (poll → collect on exit /
    terminate when wedged). Kept as a protocol so tier-2 tests can script exact
    exit/terminate sequences deterministically instead of spawning real children
    (docs/plan-v1.md §7)."""

    def poll(self) -> int | None:
        """The child's exit code once finished, None while still running."""
        ...

    def collect(self) -> tuple[int, str, str]:
        """(exit_code, stdout, stderr) — only called after poll() reported an exit."""
        ...

    def terminate(self) -> None:
        """Best-effort TERM → short grace → KILL. Never raises: a failed kill must not break
        the caller's classification path, which still records the run and reaps the pane."""


class _RealWatchdogProcess:
    """subprocess.Popen adapter satisfying WatchdogProcess. Output is captured via pipes;
    herdr's prompt --wait emits its single small JSON blob only at settle, so not draining
    the pipes while the poll loop runs cannot deadlock the child."""

    def __init__(self, proc: subprocess.Popen[str]) -> None:
        self._proc = proc

    def poll(self) -> int | None:
        return self._proc.poll()

    def collect(self) -> tuple[int, str, str]:
        stdout, stderr = self._proc.communicate()
        return (
            self._proc.returncode,
            stdout or "",
            stderr or "",
        )

    def terminate(self) -> None:
        try:
            self._proc.terminate()
            try:
                self._proc.wait(timeout=WATCHDOG_KILL_GRACE_S)
            except subprocess.TimeoutExpired:
                self._proc.kill()
                # Even SIGKILL gets a bounded reap: a child stuck in uninterruptible kernel
                # sleep would otherwise block the watchdog loop forever. Nothing more can be
                # done at that point — log and leave the reaping to init.
                try:
                    self._proc.wait(timeout=WATCHDOG_KILL_GRACE_S)
                except subprocess.TimeoutExpired:
                    log.warning(
                        "herdr prompt child %s survived SIGKILL for %.0fs; giving up on "
                        "the reap",
                        self._proc.pid,
                        WATCHDOG_KILL_GRACE_S,
                    )
        except Exception as e:  # noqa: BLE001 — best-effort kill must never raise into the wait loop
            log.warning("could not terminate herdr prompt child: %s", e)


class PopenFactory(Protocol):
    """The seam tier-2 tests fake for the watchdog's child process; the default spawns a real
    Popen. Sibling of CommandRunner: reads/polls still go through `runner`, only the long-
    lived prompt child is created here."""

    def __call__(self, argv: list[str]) -> WatchdogProcess: ...


def _popen_process(argv: list[str]) -> WatchdogProcess:
    return _RealWatchdogProcess(
        subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
    )


@dataclass(frozen=True, slots=True)
class HerdrClient:
    """Wraps `herdr` subcommands used by this project. Construct with a fake `runner` in tests;
    the default is a real subprocess call."""

    runner: CommandRunner = _subprocess_runner
    bin_path: str = HERDR_BIN
    popen_factory: PopenFactory = _popen_process

    def _call(
        self, args: list[str], *, timeout_s: float = DEFAULT_CALL_TIMEOUT_S
    ) -> dict[str, object]:
        """Runs one herdr call, always bounded: a call that outlives `timeout_s` raises
        HerdrCliError (exit_code 124) via `_parse_result`."""
        argv = [self.bin_path, *args]
        exit_code, stdout, stderr = self.runner(argv, timeout_s=timeout_s)
        return self._parse_result(
            args, exit_code=exit_code, stdout=stdout, stderr=stderr
        )

    def _parse_result(
        self,
        args: list[str],
        *,
        exit_code: int,
        stdout: str,
        stderr: str,
    ) -> dict[str, object]:
        """Maps one completed herdr invocation's (exit_code, stdout, stderr) onto _call's
        return-or-raise contract. Shared by `_call` and the watchdog's Popen path so child
        exits parse identically no matter how the process was waited on."""
        if exit_code == 124:
            raise HerdrCliError(
                f"herdr call timed out: {' '.join(args)}", exit_code=exit_code
            )
        if exit_code == 2:
            raise HerdrCliError(
                f"herdr CLI syntax error: {stderr.strip()}", exit_code=exit_code
            )
        if exit_code == 1:
            body = _try_parse_json(stderr) or _try_parse_json(stdout)
            raise HerdrCliError(
                f"herdr server error running {' '.join(args)}: {stderr.strip() or stdout.strip()}",
                exit_code=exit_code,
                error_body=body,
            )
        if exit_code != 0:
            raise HerdrCliError(
                f"herdr exited {exit_code} running {' '.join(args)}: {stderr.strip()}",
                exit_code=exit_code,
            )
        body = _try_parse_json(stdout)
        if body is None:
            raise HerdrCliError(
                f"herdr returned non-JSON stdout for: {' '.join(args)}", exit_code=0
            )
        return body

    # -- workspace / worktree / pane creation ------------------------------------------------

    def worktree_create(
        self, *, cwd: str, branch: str, base: str, label: str | None = None
    ) -> str:
        """Returns the new workspace's root pane id. Unchanged contract: only the pane
        id is read, so a response carrying no `result.worktree.path` still works — use
        `worktree_create_full` when the path/branch are needed too (issue 054 phase A)."""
        body = self._call(
            _worktree_create_argv(cwd=cwd, branch=branch, base=base, label=label),
            timeout_s=WORKTREE_CREATE_TIMEOUT_S,
        )
        return _extract_pane_id(body, path=("result", "root_pane", "pane_id"))

    def worktree_create_full(
        self, *, cwd: str, branch: str, base: str, label: str | None = None
    ) -> WorktreeInfo:
        """Same argv as `worktree_create`, but the full result: the worktree's absolute
        `path`, the `branch` it was created on, and the root pane id. `pipeline_prepare`
        needs all three (the path is the worker's cwd, the branch is the run's only
        branch, the pane hosts the per-stage agents).

        `path` and `branch` both live *under* `result.worktree` — the
        `worktree_created` variant of herdr's `ResponseResult` requires `worktree` and
        has no top-level `branch` at all (tests/fixtures/api-schema.json; live `herdr
        0.8.2` confirms), so reading a sibling `result.branch` raises on every call."""
        body = self._call(
            _worktree_create_argv(cwd=cwd, branch=branch, base=base, label=label),
            timeout_s=WORKTREE_CREATE_TIMEOUT_S,
        )
        return WorktreeInfo(
            path=_extract_str(body, path=("result", "worktree", "path")),
            branch=_extract_str(body, path=("result", "worktree", "branch")),
            root_pane_id=_extract_pane_id(
                body, path=("result", "root_pane", "pane_id")
            ),
        )

    def workspace_create(
        self, *, cwd: str, label: str | None = None, env: dict[str, str] | None = None
    ) -> str:
        """Creates a workspace and returns its id. `env` is the `--env KEY=VALUE` pair
        the pipeline's shared workspace requires (`HERDR_ENV=1`, without which every
        `herdr` call from inside the workspace's agent settles `blocked` — see
        docs/pipeline/design.md)."""
        args = ["workspace", "create", "--cwd", cwd]
        if label:
            args += ["--label", label]
        for key, value in (env or {}).items():
            args += ["--env", f"{key}={value}"]
        body = self._call(args)
        return _extract_str(body, path=("result", "workspace", "workspace_id"))

    def workspace_list(self) -> list[WorkspaceEntry]:
        """Every known workspace as herdr reports it, for locate-or-create lookups.
        Returns the entries reduced to the keys callers read; an empty list when the
        server reports none.

        There is **no `cwd` key** — live `herdr 0.8.2` `workspace list` entries are
        `workspace_id, label, number, focused, pane_count, tab_count, active_tab_id,
        agent_status` plus, for a workspace rooted in a checkout, a `worktree` object
        carrying `checkout_path`/`repo_root`/`is_linked_worktree`. `worktree` is absent
        entirely (not null) for a workspace whose cwd is not a checkout. `checkout_path`
        is therefore the only way to tell two same-labelled workspaces apart, and
        `_ensure_shared_workspace` (pipeline_prepare) relies on it."""
        body = self._call(["workspace", "list"], timeout_s=10)
        return _parse_workspace_list(body)

    def tab_create(self, *, cwd: str, label: str | None = None) -> str:
        """Returns the new tab's root pane id. Used for `workspace: root` jobs."""
        args = ["tab", "create", "--cwd", cwd, "--no-focus"]
        if label:
            args += ["--label", label]
        body = self._call(args)
        return _extract_pane_id(body, path=("result", "root_pane", "pane_id"))

    # -- agent lifecycle -----------------------------------------------------------------------

    def agent_start(
        self,
        *,
        name: str,
        kind: str,
        pane_id: str,
        start_timeout_ms: int,
        model: str | None = None,
        session_id: str | None = None,
    ) -> None:
        if kind == OPENCODE_KIND:
            self._mark_opencode_highlights_seen()
        created: str | None = None
        if kind == OPENCODE_KIND and model is not None:
            # opencode 2 has no model flag; the model lives on the session the TUI opens.
            split_provider_model(model)  # a bare id fails before any call is made
            self._require_opencode_service()
            self._require_opencode_model(model)
            if session_id is None:
                created = session_id = self._opencode_create_session(pane_id, model)
            else:
                self._opencode_switch_model(session_id, model)
        started = False
        try:
            args = build_agent_start_args(
                name=name,
                kind=kind,
                pane_id=pane_id,
                start_timeout_ms=start_timeout_ms,
                model=model,
                session_id=session_id,
            )
            self._call(args, timeout_s=start_timeout_ms / 1000 + 10)
            started = True
        finally:
            # A session this call created is orphaned when its TUI never opened (an
            # `agent_name_taken` collision that the caller retries, a start timeout): the
            # retry creates its own. A resumed session is never ours to delete.
            if created is not None and not started:
                self._opencode_remove_session(created)

    def _mark_opencode_highlights_seen(self) -> None:
        """Best-effort (issue 089): keeps opencode's one-time "What's new" dialog from
        swallowing the first prompt after an upgrade. A failure only logs: the start itself
        reports whatever is really wrong (a missing binary raises there)."""
        try:
            exit_code, stdout, _stderr = self.runner(
                [opencode_bin(), "--version"], timeout_s=OPENCODE_API_TIMEOUT_S
            )
            match = _OPENCODE_VERSION.search(stdout) if exit_code == 0 else None
            if match is None:
                log.warning(
                    "cannot read the opencode version (%r); the what's-new dialog "
                    "may block the first prompt",
                    stdout.strip()[:80],
                )
            elif mark_opencode_highlights_seen(match.group(1)):
                log.info("marked opencode %s highlights as seen", match.group(1))
        except OSError as e:
            log.warning("could not mark opencode highlights as seen: %s", e)

    def _require_opencode_service(self) -> None:
        """Raises HerdrCliError unless opencode's background service is already running.

        `opencode api` starts the service when it is stopped, in the caller's cgroup and
        environment (verified 2026-11-24 with `systemd-run --user`): started from the tick
        unit it would lack the provider keys that only `herdr-server.service`'s
        EnvironmentFile carries, and a oneshot unit's exit kills it, taking every pane's
        opencode with it. So this process never starts it: `service status` is read-only
        and prints the URL when running, `stopped` otherwise. (Racy by milliseconds if the
        service dies between this check and the call; `deploy/systemd/opencode-service
        .service` keeps it up.)"""
        exit_code, stdout, stderr = self.runner(
            [opencode_bin(), "service", "status"], timeout_s=OPENCODE_API_TIMEOUT_S
        )
        status = stdout.strip().splitlines()[0] if stdout.strip() else ""
        if exit_code != 0 or not status.startswith("http"):
            raise HerdrCliError(
                "opencode background service is not running "
                f"(`opencode service status`: {(status or stderr.strip())[:120]!r}); "
                "refusing to start it from this process, where it would lack the "
                "provider keys and die with the unit. Start opencode-service.service "
                "(deploy/systemd)",
                exit_code=exit_code or 1,
            )

    def _require_opencode_model(self, model: str) -> None:
        """Raises HerdrCliError when `model` is not in this host's `opencode models`.

        The server accepts an unknown id on `session.create` and `session.switchModel`
        (200); the TUI then shows `<id> (unavailable)` and the failure surfaces only at
        the first prompt. An unreadable catalog is "unverifiable" and never blocks a
        start (the same rule as `pipeline_prepare`)."""
        try:
            listed = list_opencode_models(self.runner)
        except RuntimeError as e:
            log.warning(
                "cannot verify opencode model %r (starting anyway): %s", model, e
            )
            return
        if not listed:
            # Exit 0 with no ids (seen with an empty opencode state): not a catalog.
            log.warning("opencode models listed nothing; cannot verify %r", model)
            return
        if model not in listed:
            raise HerdrCliError(
                f"opencode model {model!r} is not in this host's catalog "
                "(`opencode models`): check the job's model / fallback_model",
                exit_code=1,
            )

    def _opencode_create_session(self, pane_id: str, model: str) -> str:
        """A new session on `model`, in the pane's cwd (without a location the server
        files it under its own default directory). Verified live on opencode 2.4.1: the
        session's model wins over the global config and the TUI's remembered model."""
        body = self._opencode_api(
            opencode_session_create_args(model, self.pane_cwd(pane_id))
        )
        return _extract_str(body, path=("data", "id"))

    def _opencode_switch_model(self, session_id: str, model: str) -> None:
        provider, model_id = split_provider_model(model)
        self._opencode_api(
            [
                "session.switchModel",
                "--param",
                f"sessionID={session_id}",
                "-d",
                json.dumps({"model": {"providerID": provider, "id": model_id}}),
            ]
        )

    def _opencode_remove_session(self, session_id: str) -> None:
        """Best-effort: a failed cleanup must not replace the start error being raised."""
        try:
            self._opencode_api(["session.remove", "--param", f"sessionID={session_id}"])
        except (HerdrCliError, OSError) as e:
            log.warning(
                "could not remove orphaned opencode session %s: %s", session_id, e
            )

    def opencode_background_busy(self, session_id: str) -> bool:
        """True while opencode 2 still has background work for `session_id` (issue 094).

        opencode runs `subagent` calls in the background: the parent session goes `idle`
        (so herdr reports it settled) while they run, then wakes again on their result.
        Verified live on the Pi (opencode 2.4.1): during a subagent the session is absent
        from `session.active` and `experimental.job.list` (sessionID, descendants) shows a
        `running` job; once the child ends the job disappears as the parent re-enters
        `session.active`. Busy when either says so.

        A bare `opencode api` starts a stopped service in this process (see
        `_require_opencode_service`), so the read-only `service status` check comes first,
        as in `agent_start`. `--server <url>` is no way around it: the service answers it
        with "requires a password" (checked on the Pi, 2026-11-25), while a bare call
        authenticates itself. The `service status` check does not cover the reads after it
        (job.list, session.active), and a drain polls every 15 s, so that millisecond
        window is hit far more often than in `agent_start`; a service dying inside it
        already takes the panes' opencode with it. Raises OpencodeJobsUnsupported on an opencode without
        `experimental.job.list` (2.1.4), HerdrCliError on any other failure."""
        self._require_opencode_service()
        jobs = self._opencode_read(
            ["experimental.job.list", "--param", f"sessionID={session_id}"]
            + ["--param", "descendants=true"],
        )
        data = jobs.get("data")
        if not isinstance(data, list):
            raise HerdrCliError(
                f"unexpected job.list response shape: {jobs!r}", exit_code=0
            )
        if any(isinstance(j, dict) and j.get("status") == "running" for j in data):
            return True
        active = self._opencode_read(["session.active"]).get("data")
        if not isinstance(active, dict):
            raise HerdrCliError(
                f"unexpected session.active response shape: {active!r}", exit_code=0
            )
        return session_id in active

    def _opencode_read(self, args: list[str]) -> dict[str, object]:
        argv = [opencode_bin(), "api", *args]
        exit_code, stdout, stderr = self.runner(argv, timeout_s=OPENCODE_API_TIMEOUT_S)
        if exit_code != 0:
            # The "Operation not found" line sits after a stack trace; read all of it.
            if "Operation not found" in stdout + stderr:
                raise OpencodeJobsUnsupported(
                    f"opencode api has no {args[0]}", exit_code=exit_code
                )
            raise HerdrCliError(
                f"opencode api {args[0]} failed (exit {exit_code}): "
                f"{(stdout or stderr).strip()[:300]}",
                exit_code=exit_code,
            )
        body = _try_parse_json(stdout)
        if body is None:
            raise HerdrCliError(
                f"opencode api {args[0]}: not JSON: {stdout[:120]!r}", exit_code=0
            )
        return body

    def agent_current_status(self, target: str) -> AgentStatus | None:
        """A fresh `agent get` read of `target`'s status (None for a value outside herdr's
        schema). Raises HerdrCliError like the other `agent get` readers."""
        return _extract_status(self._call(["agent", "get", target]))

    def pane_cwd(self, pane_id: str) -> str:
        body = self._call(["pane", "get", pane_id], timeout_s=10)
        return _extract_str(body, path=("result", "pane", "cwd"))

    def _opencode_api(self, args: list[str]) -> dict[str, object]:
        """One `opencode api` call. Exits 1 and prints the error body on an HTTP error, so
        any failure surfaces as HerdrCliError and keeps the `agent_start_failed` path."""
        argv = [opencode_bin(), "api", *args]
        exit_code, stdout, stderr = self.runner(argv, timeout_s=OPENCODE_API_TIMEOUT_S)
        if exit_code != 0:
            raise HerdrCliError(
                f"opencode api {args[0]} failed (exit {exit_code}): "
                f"{(stdout or stderr).strip()[:300]}",
                exit_code=exit_code,
            )
        return _try_parse_json(stdout) or {}

    def agent_prompt(self, *, target: str, text: str) -> None:
        """Sends a prompt and returns once Herdr has accepted it, without waiting for the
        agent to settle (the Telegram cold-start path, issue 024)."""
        self._call(["agent", "prompt", target, text])

    def agent_prompt_wait(
        self, *, target: str, text: str, timeout_ms: int
    ) -> AgentStatus | None:
        """Sends the prompt, waits for settle, and returns the settled agent_status (None
        when herdr reports a value outside its schema)."""
        args = ["agent", "prompt", target, text, "--wait", "--timeout", str(timeout_ms)]
        body = self._call(args, timeout_s=timeout_ms / 1000 + 30)
        return _extract_status(body)

    def agent_prompt_wait_with_watchdog(
        self,
        *,
        target: str,
        text: str,
        timeout_ms: int,
        poll_interval_s: float = PROMPT_WATCHDOG_POLL_S,
        on_poll: Callable[[str], str | None] | None = None,
    ) -> AgentStatus | None:
        """agent_prompt_wait with a mid-run fast-fail watchdog (phase 2,
        docs/pipeline/runs/<run_id>/spec.md). Runs `herdr agent prompt --wait` under Popen
        and, every poll_interval_s while the child is still running, feeds
        agent_read_visible's screen text to `on_poll`. A non-None return means the caller
        confirmed a failure marker (stability gating across polls is the caller's job): the
        delivered-but-wedged child is terminated (TERM → grace → KILL, never raising) and
        PromptWatchdogKilled is raised carrying the matched marker plus the screen text that
        triggered it. Poll reads are inert: any CLI/server failure yields "" into on_poll,
        never an exception — an unreachable server degrades to today's timeout path. With no
        marker ever confirmed this is behavior-identical to agent_prompt_wait: child exits
        parse through _parse_result (including the exit-124 wrapper timeout at
        timeout_ms + PROMPT_WAIT_GRACE_S) and the settled agent_status comes back (None when herdr reports a value outside its
        schema)."""
        args = ["agent", "prompt", target, text, "--wait", "--timeout", str(timeout_ms)]
        proc = self.popen_factory([self.bin_path, *args])
        deadline = time.monotonic() + timeout_ms / 1000 + PROMPT_WAIT_GRACE_S
        while True:
            if proc.poll() is not None:
                exit_code, stdout, stderr = proc.collect()
                body = self._parse_result(
                    args, exit_code=exit_code, stdout=stdout, stderr=stderr
                )
                return _extract_status(body)
            if time.monotonic() >= deadline:
                proc.terminate()
                raise HerdrCliError(
                    f"herdr call timed out: {' '.join(args)}", exit_code=124
                )
            if on_poll is not None:
                try:
                    screen = self.agent_read_visible(target)
                except HerdrCliError, OSError:
                    # agent_read_visible already returns "" on CLI failures; this also covers
                    # a vanished herdr binary / dead server surfacing as OSError.
                    screen = ""
                marker = on_poll(screen)
                if marker is not None:
                    proc.terminate()
                    raise PromptWatchdogKilled(
                        f"failure marker matched; prompt child terminated: {marker!r}",
                        marker=marker,
                        screen_text=screen,
                    )
            remaining = deadline - time.monotonic()
            time.sleep(min(max(poll_interval_s, 0.0), max(remaining, 0.0)))

    def agent_session_id(self, target: str) -> str | None:
        """Best-effort: the agent's underlying CLI session id (e.g. an opencode `ses_...`
        id) from `agent get`'s `agent_session.value`, or None on any CLI/shape failure —
        same best-effort contract as agent_read_visible. Callers capture this
        before closing a settled run's pane so a human can later resume and inspect the
        conversation (`herdr agent start ... -s <session_id>`) without the pane/process
        needing to stay resident just for that purpose (pane-lifecycle v2 for routine
        jobs)."""
        exit_code, stdout, _stderr = self.runner(
            [self.bin_path, "agent", "get", target], timeout_s=10
        )
        if exit_code != 0:
            return None
        body = _try_parse_json(stdout)
        if body is None:
            return None
        try:
            value = _extract_str(
                body, path=("result", "agent", "agent_session", "value")
            )
        except HerdrCliError:
            return None
        return value or None

    def agent_read_visible(self, target: str, *, lines: int = 200) -> str:
        """`herdr agent read` against the currently-rendered viewport (`--source visible`). While an
        agent is unsettled herdr rejects recent-unwrapped reads with agent_not_idle — observed
        live 2026-08-23 ("alternate-screen history can only be captured by scrolling while
        idle") — and failure-path agents are definitionally unsettled, so post-mortem screen
        capture needs the viewport rather than recent-unwrapped. Best-effort: "" on any
        failure."""
        args = [
            "agent",
            "read",
            target,
            "--source",
            "visible",
            "--lines",
            str(lines),
        ]
        exit_code, stdout, _stderr = self.runner([self.bin_path, *args], timeout_s=30)
        return stdout if exit_code == 0 else ""

    def agent_interactive_ready(self, target: str) -> bool:
        """True when the target agent's TUI reports itself ready to accept typed input.
        Prompting before readiness fails server-side (~5s in, EmptyResponse) — observed live
        against OpenCode and Claude TUIs seconds after start (Pi deploy 2026-08-22). A response
        without the flag is treated as ready (fail-open) so older herdr builds keep working; a
        malformed shape raises HerdrCliError like the sibling parsers do, which the readiness
        poll loop in agent_run.py swallows and retries."""
        body = self._call(["agent", "get", target])
        result = body.get("result")
        agent = result.get("agent") if isinstance(result, dict) else None
        if not isinstance(agent, dict):
            raise HerdrCliError(
                f"unexpected herdr agent response shape: {body!r}", exit_code=0
            )
        ready = agent.get("interactive_ready")
        return ready if isinstance(ready, bool) else True

    def agent_statuses(self) -> dict[str, AgentStatus]:
        """Maps every currently-registered agent name to its `agent_status`. A name stays
        registered (and shows up here) long after its run has settled to idle/done, until the
        tab is closed — callers that want "still actively running" must filter by status
        against LIVE_AGENT_STATUSES, not just check for name presence. An entry whose status
        is outside herdr's schema is dropped: it is never live, so no caller can act on it."""
        statuses: dict[str, AgentStatus] = {}
        for agent in self._agent_list():
            name = agent.get("name")
            status = agent.get("agent_status")
            if name and status:
                statuses[name] = status
        return statuses

    def settled_agent_pane(self, name: str) -> str | None:
        """The pane_id hosting registered agent `name`, if its status is settled
        (idle/done). None when absent, still working, blocked, unknown, or status
        unreadable. Reaping the pane rather than its workspace preserves sibling tabs/panes
        the user may have opened to inspect the last run."""
        matched = [a for a in self._agent_list() if a.get("name") == name]
        if not matched:
            return None
        for agent in matched:
            if agent.get("agent_status") not in SETTLED_AGENT_STATUSES:
                return None
        return matched[0].get("pane_id") or None

    def sticky_agent_pane(self, name: str) -> tuple[str, AgentStatus] | None:
        """`(pane_id, status)` for a registered agent `name` whose status is blocked or
        unknown — the "sticky under cron" states `settled_agent_pane` deliberately refuses
        to reap. None when the name is absent, still working, settled (idle/done), or its
        pane/status is unreadable. The inverse filter of `settled_agent_pane`:
        `agent_run` calls this ONLY after `agent start` fails with `agent_name_taken`, to force-close a
        prior run's parked agent that would otherwise wedge every future run (issue 051).
        Raises HerdrCliError on an unexpected response shape, like its `settled_agent_*`
        siblings."""
        for agent in self._agent_list():
            if agent.get("name") != name:
                continue
            status = agent.get("agent_status")
            pane_id = agent.get("pane_id")
            if status in STICKY_AGENT_STATUSES and pane_id:
                return pane_id, status
        return None

    def live_pipeline_agent_panes(self, run_id: str) -> dict[str, str]:
        """Every registered `pl-<N>-<run_id>` agent still reporting a LIVE_AGENT_STATUSES
        status (working), mapped to its pane_id — used by the pipeline stall watchdog
        (issue 031) to find the worker an orchestrator that died silently left running.
        Scoped to names starting with "pl-" so an unrelated `rt-<job>` routine agent can
        never be swept up, and matched by `run_id` substring case-insensitively (herdr
        lowercases agent names on registration — see `dispatch_common._is_job_agent`). Empty dict
        when nothing matches; raises HerdrCliError on an unexpected response shape like
        its settled_agent_* siblings."""
        return {
            name: pane_id
            for name, (status, pane_id) in self.pipeline_agent_panes_by_status(
                run_id
            ).items()
            if status in LIVE_AGENT_STATUSES
        }

    def pipeline_agent_panes(self, run_id: str) -> dict[str, str]:
        """Every registered `pl-<N>-<run_id>` agent mapped to its pane_id, whatever its
        status. For a run known to be dead because the host rebooted under it: herdr
        restores a pane's agent at boot (reporting `blocked`), and those resurrected
        agents hold memory forever unless closed — see `live_pipeline_agent_panes` for
        the name scoping."""
        return {
            name: pane_id
            for name, (_status, pane_id) in self.pipeline_agent_panes_by_status(
                run_id
            ).items()
        }

    def pipeline_agent_panes_by_status(
        self, run_id: str
    ) -> dict[str, tuple[AgentStatus | None, str]]:
        """`pl-<N>-<run_id>` agent name -> (agent_status, pane_id)."""
        lowered_run_id = run_id.lower()
        return {
            name: entry
            for name, entry in self.agent_panes_by_status().items()
            if name.lower().startswith("pl-") and lowered_run_id in name.lower()
        }

    def agent_panes_by_status(self) -> dict[str, tuple[AgentStatus | None, str]]:
        """Every registered agent name -> (agent_status, pane_id). The status is None when
        herdr reported a value outside its schema: callers close these panes whatever the
        status, so such an agent is kept rather than dropped. Raises HerdrCliError on an
        unexpected response shape like its settled_agent_* siblings."""
        panes: dict[str, tuple[AgentStatus | None, str]] = {}
        for agent in self._agent_list():
            name = agent.get("name")
            pane_id = agent.get("pane_id")
            if name is not None and "agent_status" in agent and pane_id:
                panes[name] = (agent["agent_status"], pane_id)
        return panes

    def _agent_list(self) -> list[AgentEntry]:
        body = self._call(["agent", "list"], timeout_s=10)
        return _parse_agent_list(body)

    def pane_close(self, pane_id: str) -> None:
        self._call(["pane", "close", pane_id], timeout_s=10)

    # -- misc -----------------------------------------------------------------------------------

    def notification_show(
        self, title: str, *, body: str | None = None, sound: str = "none"
    ) -> None:
        args = ["notification", "show", title, "--sound", sound]
        if body:
            args += ["--body", body]
        self._call(args)


def build_agent_start_args(
    *,
    name: str,
    kind: str,
    pane_id: str,
    start_timeout_ms: int,
    model: str | None = None,
    session_id: str | None = None,
) -> list[str]:
    """Builds the `agent start` argv (without the leading `herdr` binary). Shared by
    `HerdrClient.agent_start` and `runner.build_dry_run_argv` so the two can't drift.

    claude/codex: a model emits `--model <model>` after the `--` separator, and
    `session_id` emits `-s <id>` after it (the documented resume form, stage 7 in
    `docs/pipeline/design.md`). A `session_id` with no `model` is rejected rather than
    silently dropped.

    opencode: there is no model flag (opencode 2 rejects `-m`). The model is set on the
    session beforehand by `HerdrClient.agent_start`, so this only emits `-- -s <id>`;
    a model without a session id is a caller bug."""
    args = [
        "agent",
        "start",
        name,
        "--kind",
        kind,
        "--pane",
        pane_id,
        "--timeout",
        str(start_timeout_ms),
    ]
    if kind == OPENCODE_KIND:
        if model is not None and session_id is None:
            raise ValueError(
                "opencode selects its model on the session: create or switch it first "
                "and pass its session_id"
            )
        if session_id is not None:
            args += ["--", "-s", session_id]
        return args
    if model is not None:
        flag = AGENT_MODEL_FLAGS.get(kind)
        if flag is None:
            raise ValueError(
                f"agent kind {kind!r} has no known native model flag "
                f"(supported: {sorted(AGENT_MODEL_FLAGS)})"
            )
        args += ["--", flag, model]
        if session_id is not None:
            args += ["-s", session_id]
    elif session_id is not None:
        raise ValueError(
            f"agent_start(session_id={session_id!r}) requires a model: the documented "
            f"resume form is `--model <model> -s <session_id>`, which only exists after "
            f"the `--` separator emitted for a model flag"
        )
    return args


def _worktree_create_argv(
    *, cwd: str, branch: str, base: str, label: str | None
) -> list[str]:
    """The `worktree create` argv, shared by `worktree_create` and
    `worktree_create_full` so the two can't drift (the same reason
    `build_agent_start_args` exists for `agent start`)."""
    args = [
        "worktree",
        "create",
        "--cwd",
        cwd,
        "--branch",
        branch,
        "--base",
        base,
        "--no-focus",
    ]
    if label:
        args += ["--label", label]
    return args


def _try_parse_json(text: str) -> dict[str, object] | None:
    text = text.strip()
    if not text:
        return None
    try:
        parsed: object = json.loads(text)
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _result_list(
    body: Mapping[str, object], key: str, *, kind: str
) -> list[Mapping[str, object]]:
    """`body.result.<key>` as a list of its dict entries (non-dict entries skipped), raising
    the shared shape error when `result` is not an object or `<key>` is not a list."""
    result = body.get("result")
    entries = result.get(key) if isinstance(result, dict) else None
    if not isinstance(entries, list):
        raise HerdrCliError(
            f"unexpected herdr {kind} response shape: {body!r}", exit_code=0
        )
    return [e for e in entries if isinstance(e, dict)]


def _str_key(entry: Mapping[str, object], key: str) -> str | None:
    value = entry.get(key)
    return value if isinstance(value, str) else None


def _parse_agent_list(body: Mapping[str, object]) -> list[AgentEntry]:
    """Narrows an `agent list` response. Keys of the wrong type are omitted; a string
    `agent_status` is kept, as None when it is outside the schema."""
    agents: list[AgentEntry] = []
    for raw in _result_list(body, "agents", kind="agent"):
        agent: AgentEntry = {}
        if (name := _str_key(raw, "name")) is not None:
            agent["name"] = name
        if (status := _str_key(raw, "agent_status")) is not None:
            agent["agent_status"] = _parse_status(status)
        if (pane_id := _str_key(raw, "pane_id")) is not None:
            agent["pane_id"] = pane_id
        if (workspace_id := _str_key(raw, "workspace_id")) is not None:
            agent["workspace_id"] = workspace_id
        agents.append(agent)
    return agents


def _parse_workspace_list(body: Mapping[str, object]) -> list[WorkspaceEntry]:
    workspaces: list[WorkspaceEntry] = []
    for raw in _result_list(body, "workspaces", kind="workspace"):
        workspace: WorkspaceEntry = {}
        if (workspace_id := _str_key(raw, "workspace_id")) is not None:
            workspace["workspace_id"] = workspace_id
        if (label := _str_key(raw, "label")) is not None:
            workspace["label"] = label
        raw_worktree = raw.get("worktree")
        if isinstance(raw_worktree, dict):
            worktree: WorkspaceWorktree = {}
            if (checkout := _str_key(raw_worktree, "checkout_path")) is not None:
                worktree["checkout_path"] = checkout
            workspace["worktree"] = worktree
        workspaces.append(workspace)
    return workspaces


def _extract_pane_id(body: Mapping[str, object], *, path: tuple[str, ...]) -> str:
    node: object = body
    for key in path:
        if not isinstance(node, dict) or key not in node:
            raise HerdrCliError(
                f"unexpected herdr response shape, missing {path}: {body!r}",
                exit_code=0,
            )
        node = node[key]
    if not isinstance(node, str):
        raise HerdrCliError(
            f"unexpected herdr response shape at {path}: {body!r}", exit_code=0
        )
    return node


def _extract_str(body: Mapping[str, object], *, path: tuple[str, ...]) -> str:
    node: object = body
    for key in path:
        if not isinstance(node, dict) or key not in node:
            raise HerdrCliError(
                f"unexpected herdr response shape, missing {path}: {body!r}",
                exit_code=0,
            )
        node = node[key]
    if not isinstance(node, str):
        raise HerdrCliError(
            f"unexpected herdr response shape at {path}: {body!r}", exit_code=0
        )
    return node


def _is_agent_status(value: str) -> TypeIs[AgentStatus]:
    return value in AGENT_STATUSES


def _parse_status(status: str) -> AgentStatus | None:
    """`status` as an `AgentStatus`, or None (with a warning) when herdr reported a value
    outside its schema."""
    if not _is_agent_status(status):
        log.warning("herdr reported unrecognized agent_status %r", status)
        return None
    return status


def _extract_status(body: Mapping[str, object]) -> AgentStatus | None:
    result = body.get("result")
    agent = result.get("agent") if isinstance(result, dict) else None
    if not isinstance(agent, dict) or "agent_status" not in agent:
        raise HerdrCliError(
            f"unexpected herdr agent response shape: {body!r}", exit_code=0
        )
    status = agent["agent_status"]
    if not isinstance(status, str):
        raise HerdrCliError(f"unexpected agent_status type in: {body!r}", exit_code=0)
    return _parse_status(status)
