"""Runs one agent in one pane, from start to close (issue 109).

`run_agent` is the whole run: open the pane, start the agent, wait until it accepts input,
send the prompt, work out how it ended, save the screen and close the pane. It reports what
it saw (`AgentEnd`) and records nothing: worktrees, prompts, settle gates, history rows and
notifications belong to the flows that call it. `start_agent` is its first half, for a
caller that keeps the pane while it judges the work (the pipeline's stages).
`run_agent_with_fallback` adds one more run on `fallback_model` after a quota wall.
"""

import logging
import subprocess
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
from typing import Final, Literal, NotRequired, TypedDict

from herdr_routines.config import OPENCODE_KIND, Job
from herdr_routines.herdr import (
    AGENT_STATUS_BLOCKED,
    AGENT_STATUS_UNKNOWN,
    SETTLED_AGENT_STATUSES,
    AgentStatus,
    HerdrClient,
    HerdrCliError,
    PromptWatchdogKilled,
)
from herdr_routines.reasons import Reason, ReasonText
from herdr_routines.wait_loop import (
    PROMPT_RETRY_DELAYS_S,
    drain_opencode_background,
    prompt_with_watchdog,
    settled_screen_marker,
)
from herdr_routines.wait_loop import (
    error_body_code as _error_body_code,
)
from herdr_routines.wait_loop import (
    matched_failure_marker as _matched_failure_marker,
)

log = logging.getLogger(__name__)

# A fallback is not started with less time left than the smaller of this and half the limit.
MIN_FALLBACK_MS: Final = 300_000

# Prepended to the prompt of a second agent run on another model. The failed one may have
# left edits or commits in the worktree, which the second one starts from.
FALLBACK_PREAMBLE: Final = (
    "A previous attempt at this task, on a different model, failed with a provider "
    "error or ran out of quota part-way through. It may have left work in this "
    "worktree: check `git status`, `git diff` and `git log` first, keep what is "
    "correct, and finish the task below exactly as instructed. It may also have pushed a "
    "branch, opened a PR or replied on GitHub: look there before doing any of that again."
)

# How often _wait_for_agent_ready re-checks `agent get` while waiting for the agent's TUI to
# accept typed input. Module-level so tests can zero it out.
READY_POLL_INTERVAL_S = 1.0


# Screen markers scanned once after a failed prompt wait (docs/failure-reaping.md §3.2), and
# once after a settled opencode run that wrote no report (issue 091), besides the in-flight
# watchdog's two-poll scan. The first observed wedge cause: OpenCode's free-tier limit renders a "Free usage exceeded" modal
# and retries forever instead of settling. A job's `failure_markers` config overrides this
# tuple wholesale (config.py); markers appearing verbatim in the job's own prompt are skipped —
# the visible screen contains the prompt echo, so scanning would self-match.
DEFAULT_FAILURE_MARKERS: tuple[str, ...] = (
    "Free usage exceeded",  # opencode 1 and the stub upstream behind issue 091's fixtures
    "Free usage limit reached",  # Zen's real 429 on opencode 2 (captured 2026-11-26, issue 096)
    "Free limit reached",  # opencode 2 TUI's free-limit modal (real tail on the Pi 2026-11-27, issue 097)
    "You've used today's free messages",  # Zen's daily-cap notice (real tails on the Pi 2026-11-29/30, issue 100)
)


def effective_failure_markers(configured: tuple[str, ...] | None) -> tuple[str, ...]:
    """Resolve a job's markers: None means the defaults, () means scan nothing.

    One definition for every dispatch path (issue 096) — `or` here would silently turn the
    documented empty-list opt-out back on.
    """
    return DEFAULT_FAILURE_MARKERS if configured is None else configured


def failure_marker_args(markers: Sequence[str]) -> list[str]:
    """The `--failure-marker` flags that give `pipeline-run` these markers. No marker is
    sent as one empty value, since `pipeline-run` reads no flag at all as the defaults."""
    return [arg for marker in markers or ("",) for arg in ("--failure-marker", marker)]


# Bound for the one-shot no_report nudge (issue 032): a settled idle/done agent that wrote no
# (or an empty) $ROUTINE_REPORT is nudged once, on the same still-open agent, to write it. This
# is a small top-up prompt, not another full run — job.timeout_ms is already spent by the time
# this fires — so it gets its own short, fixed budget. Module-level so tests can adjust it.
NUDGE_TIMEOUT_MS = 120_000


class TmpDiagnosis(TypedDict):
    """The /tmp diagnosis shape `diagnose_tmp` fills and the tail file formats."""

    tmp_full: bool
    df_tmp: NotRequired[str]
    du_tmp: NotRequired[str]


def diagnose_tmp() -> TmpDiagnosis:
    """Best-effort /tmp disk diagnosis for agent start failures (issue 027).
    Returns dict with df_tmp, du_tmp, tmp_full keys. Never raises — the df call is
    bounded by a 5s timeout and the size tally is a bounded filesystem walk."""
    diagnosis: TmpDiagnosis = {"tmp_full": False}
    try:
        proc = subprocess.run(
            ["df", "-h", "/tmp"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        diagnosis["df_tmp"] = proc.stdout.strip()
        # Parse Use% from df output (second line, 4th column is Use%)
        for line in proc.stdout.strip().splitlines()[1:]:
            parts = line.split()
            if len(parts) >= 5:
                pct_str = parts[4].rstrip("%")
                try:
                    if int(pct_str) >= 95:
                        diagnosis["tmp_full"] = True
                except ValueError:
                    pass
    except OSError, subprocess.TimeoutExpired:
        diagnosis["df_tmp"] = "(unavailable)"
    # Size breakdown of the known /tmp offenders. Done with an iterdir tally rather
    # than `du` in a subprocess: the glob patterns would never expand without a
    # shell, so `du` would just receive literal paths and return nothing.
    try:
        tmp = Path("/tmp")
        lines: list[str] = []
        for pattern in (".3cdc*", "pytest-of-*", "opencode"):
            for entry in sorted(tmp.glob(pattern)):
                lines.append(f"{_dir_size_h(entry)}\t{entry}")
        diagnosis["du_tmp"] = "\n".join(lines)
    except OSError:
        diagnosis["du_tmp"] = "(unavailable)"
    return diagnosis


def _dir_size_h(path: Path) -> str:
    """Total size of path (recursively, if a directory), formatted like `du -h`."""
    total = 0
    entries = (
        path.rglob("*") if path.is_dir() and not path.is_symlink() else iter((path,))
    )
    for p in entries:
        try:
            total += p.lstat().st_size
        except OSError:
            pass
    size = float(total)
    for unit in ("B", "K", "M", "G"):
        if size < 1024 or unit == "G":
            return f"{size:.0f}{unit}" if unit == "B" else f"{size:.1f}{unit}"
        size /= 1024
    return f"{size:.1f}G"


@dataclass(frozen=True, slots=True)
class NewTab:
    """A tab in the ambient workspace, at `cwd`."""

    cwd: Path
    label: str


@dataclass(frozen=True, slots=True)
class NewWorktree:
    """A worktree and branch that herdr creates together with the pane."""

    repo: Path
    branch: str
    base: str
    label: str


# Whether `run_agent` leaves its pane open:
#   never         closed however the agent ended.
#   for_a_person  left open when it is blocked without a quota marker, or its status is
#                 `unknown`.
#   once_settled  as above, and also when it settled or blocked on a quota screen
#                 (root-mode jobs).
KeepPane = Literal["never", "for_a_person", "once_settled"]


@dataclass(frozen=True, slots=True)
class AgentTask:
    """One agent to run. `job` gives the kind, model, start timeout and failure markers."""

    job: Job
    name: str
    place: NewTab | NewWorktree
    prompt: str
    # What the agent must leave behind. Once it is non-empty, a settled screen is not read
    # for a quota marker. Its directory also receives `<tail_id>.tail.txt`.
    proof_path: Path
    tail_id: str
    timeout_ms: int
    # When the prompt must be over, on `time.monotonic()`, for an agent that shares the time
    # limit of one before it. Its start comes out of it.
    deadline: float | None = None
    keep_pane: KeepPane = "never"
    # Ask once more, in the same session, when it settled without `proof_path`.
    nudge: bool = False


AgentEndKind = Literal[
    "no_pane",
    "start_failed",
    "not_ready",
    "prompt_error",
    "quota",
    "blocked",
    "unsettled",
    "settled",
]


@dataclass(frozen=True, slots=True)
class AgentEnd:
    """What `run_agent` saw. The caller decides what it means."""

    kind: AgentEndKind
    # The history reason; None only for `settled`.
    reason: Reason | ReasonText | None = None
    # None if the prompt never settled, or it settled on a status herdr's schema lacks.
    status: AgentStatus | None = None
    # For `not_ready`: the last poll error, or None.
    error: str | None = None
    # Non-empty when the verdict needed the screen.
    tail: str = ""
    pane_id: str | None = None
    # Read just before closing the pane.
    session_id: str | None = None
    nudged: bool = False
    reaped_stale_agent: bool = False
    # For `start_failed` and `not_ready`.
    tmp: TmpDiagnosis | None = None
    # Set when this is the end of a second agent, on this model, after a quota wall.
    fallback_model: str | None = None

    @property
    def finished(self) -> bool:
        """The agent settled idle or done, whatever its screen shows."""
        return self.status in SETTLED_AGENT_STATUSES


@dataclass(frozen=True, slots=True)
class Started:
    pane_id: str
    reaped_stale_agent: bool


StartFailedKind = Literal["no_pane", "start_failed", "not_ready"]


@dataclass(frozen=True, slots=True)
class StartFailed:
    """An agent that was never prompted. Its pane, if one was opened, is closed again."""

    kind: StartFailedKind
    error: str | None
    pane_id: str | None = None
    reaped_stale_agent: bool = False
    tmp: TmpDiagnosis | None = None


_START_FAILED_REASONS: Final[dict[StartFailedKind, Reason]] = {
    "no_pane": "pane_creation_failed",
    "start_failed": "agent_start_failed",
    "not_ready": "agent_not_interactive",
}


def run_agent(client: HerdrClient, task: AgentTask) -> AgentEnd:
    """Run one agent once, from opening its pane to closing it. Never raises.

    Order: pane, start, ready, prompt, nudge, tail, session id, close. The caller owns the
    worktree and `task.proof_path.parent`, and removes the worktree only after this
    returns."""
    tail_path = task.proof_path.parent / f"{task.tail_id}.tail.txt"
    started = start_agent(
        client,
        name=task.name,
        kind=task.job.agent_kind,
        model=task.job.model,
        place=task.place,
        start_timeout_ms=task.job.start_timeout_ms,
        tail_path=tail_path,
    )
    if isinstance(started, StartFailed):
        return AgentEnd(
            started.kind,
            reason=_START_FAILED_REASONS[started.kind],
            error=started.error,
            pane_id=started.pane_id,
            reaped_stale_agent=started.reaped_stale_agent,
            tmp=started.tmp,
        )

    if task.deadline is not None:
        # A start that used up all of it still gets its prompt, which then ends as that of
        # any agent that ran out of time.
        left_ms = max(1, _ms_until(task.deadline))
        task = replace(task, timeout_ms=min(task.timeout_ms, left_ms))
    end = _prompt_agent(client, task, tail_path=tail_path)

    # A settle with no proof file, or an empty one, gets exactly one bounded follow-up
    # prompt to the same still-open agent (issue 032), so it must run before the pane
    # closes. Not on a quota wall: the model cannot answer.
    nudged = False
    if task.nudge and end.kind == "settled" and not has_report(task.proof_path):
        nudged = True
        try:
            _attempt_report_nudge(
                client,
                target=task.name,
                report_path=task.proof_path,
                agent_kind=task.job.agent_kind,
            )
        except (HerdrCliError, OSError) as e:
            # Never loop: any nudge failure/timeout falls straight through to the caller's
            # missing-proof path, exactly as if the nudge had never been attempted.
            log.warning("%s: no_report nudge failed: %s", task.name, e)

    keep = _keeps_pane(task.keep_pane, end)
    # Bounded visible-tail capture (issue 011): placed after the nudge so the tail reflects
    # the nudge's final screen if it ran. A verdict that read the screen has saved it
    # already, and a pane left open on an unknown status needs no copy.
    if (
        not end.tail
        and end.kind != "prompt_error"
        and not (keep and end.status == AGENT_STATUS_UNKNOWN)
    ):
        _capture_visible_tail(client, task.name, tail_path=tail_path)

    session_id: str | None = None
    if not keep:
        # Before closing: a closed pane's agent record won't answer `agent get`.
        if end.kind != "prompt_error":
            session_id = _capture_session_id(client, task.name)
        _close_run_pane(client, job_name=task.name, pane_id=started.pane_id)

    return replace(
        end,
        pane_id=started.pane_id,
        session_id=session_id,
        nudged=nudged,
        reaped_stale_agent=started.reaped_stale_agent,
    )


def has_fallback(job: Job) -> bool:
    """Whether a quota wall on `job.model` has another model to go to."""
    return bool(job.fallback_model) and job.fallback_model != job.model


def _ms_until(deadline: float) -> int:
    return round((deadline - time.monotonic()) * 1000)


def too_late_for_fallback(deadline: float, timeout_ms: int) -> str | None:
    """Why what is left until `deadline` is too little to start a second agent, or None when
    it is enough. `timeout_ms` is the limit both agents share."""
    left_ms = _ms_until(deadline)
    if left_ms >= min(MIN_FALLBACK_MS, timeout_ms // 2):
        return None
    return f"{max(0, left_ms) // 1000}s left of {timeout_ms // 1000}s"


def run_agent_with_fallback(
    client: HerdrClient,
    task: AgentTask,
    *,
    already_done: Callable[[AgentEnd], bool] | None = None,
) -> AgentEnd:
    """`run_agent`, and once more on `fallback_model` if the model hit its quota wall.

    The second agent works in the same place, is told a first one ran, and gets what is left
    of `task.timeout_ms`, its own start included, so both fit in the time limit of one.

    `already_done` is asked once about each agent the wall stopped, killed or finished, with
    or without a `fallback_model`. One whose work it finds complete comes back `settled`, and
    gets no second agent. What it cannot tell is left to the second agent, which is told to
    look on GitHub first: a PR or event worker that was killed skips its gates, and a base
    worker may have pushed without writing its report.

    Returns the second agent's end once it was prompted. Otherwise the first one stands, with
    why the second failed to start added to its error. With too little time left it is not
    started at all, and only the log says so."""
    deadline = time.monotonic() + task.timeout_ms / 1000
    first = _settled_if_done(run_agent(client, task), already_done)
    if first.kind != "quota" or not has_fallback(task.job):
        return first

    model = task.job.fallback_model
    too_late = too_late_for_fallback(deadline, task.timeout_ms)
    if too_late is not None:
        log.warning(
            "%s: quota wall with %s, not starting fallback_model=%r",
            task.name,
            too_late,
            model,
        )
        return first
    # `already_done` did not accept the first agent's work, so its proof file proves
    # nothing. Left in place it would hide a second wall, or be read as the second's work.
    try:
        task.proof_path.unlink(missing_ok=True)
    except OSError as e:
        log.warning(
            "%s: could not remove %s, not starting fallback_model=%r: %s",
            task.name,
            task.proof_path,
            model,
            e,
        )
        return first

    log.info("%s: quota wall, retrying once with fallback_model=%r", task.name, model)
    second = run_agent(
        client,
        replace(
            task,
            job=replace(task.job, model=model),
            prompt=f"{FALLBACK_PREAMBLE}\n\n{task.prompt}",
            tail_id=f"{task.tail_id}-fallback",
            deadline=deadline,
        ),
    )
    second = _settled_if_done(second, already_done)
    if second.kind in ("no_pane", "start_failed", "not_ready"):
        why = f"fallback_model={model} did not start: {second.error or second.reason}"
        return replace(first, error=_join_errors(first.error, why))
    if second.error is not None:
        second = replace(
            second, error=_join_errors(second.error, f"before it: {first.error}")
        )
    return replace(second, fallback_model=model)


def _settled_if_done(
    end: AgentEnd, already_done: Callable[[AgentEnd], bool] | None
) -> AgentEnd:
    """`end`, as `settled` when a quota wall stopped an agent whose work was complete."""
    if end.kind != "quota" or already_done is None or not already_done(end):
        return end
    return replace(end, kind="settled", reason=None, error=None)


def _join_errors(error: str | None, more: str) -> str:
    return more if error is None else f"{error}; {more}"


def start_agent(
    client: HerdrClient,
    *,
    name: str,
    kind: str,
    model: str | None,
    place: NewTab | NewWorktree,
    start_timeout_ms: int,
    session_id: str | None = None,
    tail_path: Path | None = None,
) -> Started | StartFailed:
    """Open a pane, start the agent and wait until it accepts a prompt. On success the pane
    is open and the caller owns it; on failure it is already closed. With `tail_path`, a
    failure also saves the screen and the /tmp diagnosis there. Never raises."""
    try:
        pane_id = _open_pane(client, place)
    except (HerdrCliError, OSError) as e:
        return StartFailed("no_pane", str(e))

    try:
        reaped = _start_agent_reaping_stale_collision(
            client,
            name=name,
            kind=kind,
            model=model,
            pane_id=pane_id,
            session_id=session_id,
            start_timeout_ms=start_timeout_ms,
        )
    except (HerdrCliError, OSError, ValueError) as e:
        tmp = _drop_failed_start(
            client, name=name, pane_id=pane_id, tail_path=tail_path
        )
        return StartFailed("start_failed", str(e), pane_id=pane_id, tmp=tmp)

    # The prompt must not race the TUI's own startup (see _wait_for_agent_ready): reuse
    # start_timeout_ms as the readiness bound since both describe "how long agent startup
    # may take". All poll errors are handled inside the wait, so nothing escapes this call.
    ready, last_poll_error = _wait_for_agent_ready(
        client, name, timeout_s=start_timeout_ms / 1000
    )
    if not ready:
        tmp = _drop_failed_start(
            client, name=name, pane_id=pane_id, tail_path=tail_path
        )
        return StartFailed(
            "not_ready",
            last_poll_error,
            pane_id=pane_id,
            reaped_stale_agent=reaped,
            tmp=tmp,
        )
    return Started(pane_id, reaped)


def not_ready_message(name: str, start_timeout_ms: int, poll_error: str | None) -> str:
    """The sentence routine and pipeline records use for `not_ready`."""
    error = (
        f"agent {name} did not report interactive_ready within "
        f"{start_timeout_ms}ms of start"
    )
    if poll_error:
        error = f"{error}; last poll error: {poll_error}"
    return error


def extract_prompt_excerpt(tail: str, *, max_chars: int = 300) -> str:
    """Best-effort extraction of a permission-prompt excerpt from an agent's visible
    screen tail for the blocked-notification body (issue 007). Agent-agnostic: scans
    for common permission-prompt keywords rather than agent-specific markers. Returns
    at most *max_chars* characters; returns "" when *tail* is empty or unparseable.
    Never fails — callers always get a valid string."""
    if not tail:
        return ""
    keywords = ("approve", "allow", "permission", "y/n", "[y/n]", "yes/no", "confirm")
    for line in reversed(tail.splitlines()):
        lower = line.strip().lower()
        if lower and any(kw in lower for kw in keywords):
            excerpt = line.strip()
            if len(excerpt) > max_chars:
                excerpt = excerpt[: max_chars - 3] + "..."
            return excerpt
    # No keyword match: return the last non-empty line (best-effort context).
    for line in reversed(tail.splitlines()):
        stripped = line.strip()
        if stripped:
            if len(stripped) > max_chars:
                return stripped[: max_chars - 3] + "..."
            return stripped
    return ""


def _open_pane(client: HerdrClient, place: NewTab | NewWorktree) -> str:
    if isinstance(place, NewTab):
        return client.tab_create(cwd=str(place.cwd), label=place.label)
    return client.worktree_create(
        cwd=str(place.repo), branch=place.branch, base=place.base, label=place.label
    )


def _drop_failed_start(
    client: HerdrClient, *, name: str, pane_id: str, tail_path: Path | None
) -> TmpDiagnosis | None:
    """Close the pane of an agent that was never prompted: our pane, dead run, so leave
    nothing behind to wedge later ticks on agent_name_live (docs/failure-reaping.md §3.1).
    With `tail_path`, save the screen first and then add the /tmp diagnosis to it."""
    if tail_path is None:
        _close_run_pane(client, job_name=name, pane_id=pane_id)
        return None
    _capture_visible_tail(client, name, tail_path=tail_path)
    _close_run_pane(client, job_name=name, pane_id=pane_id)
    return _best_effort_tmp_diagnosis(tail_path)


def _keeps_pane(keep: KeepPane, end: AgentEnd) -> bool:
    if keep == "never":
        return False
    if end.kind == "blocked" or end.status == AGENT_STATUS_UNKNOWN:
        return True
    if keep == "for_a_person":
        return False
    return end.finished or end.status == AGENT_STATUS_BLOCKED


def _is_agent_name_taken(error: Exception) -> bool:
    """The `herdr agent start` failure that means a prior run's agent still holds this
    recurring name (issue 051). Matched on the server error body's `code` first, with a
    message-substring fallback for a body-less shape."""
    if not isinstance(error, HerdrCliError):
        return False
    if _error_body_code(error) == "agent_name_taken":
        return True
    return "is already used" in str(error)


def _start_agent_reaping_stale_collision(
    client: HerdrClient,
    *,
    name: str,
    kind: str,
    model: str | None,
    pane_id: str,
    session_id: str | None,
    start_timeout_ms: int,
) -> bool:
    """Start `name` on `pane_id`. If the start fails
    because a prior run's blocked/unknown agent still holds the name (issue 051 — nothing answers a cron job's
    blocked prompt, so it wedges every subsequent run), force-close that agent's pane and
    retry the start exactly once. Returns True iff a stale agent was reaped. Propagates
    the start error unchanged when the collision is not reapable (agent still working, or
    the retry also failed) — the caller's existing failure handling takes it from there.

    `session_id` is threaded through the same `partial` (issue 056 §8) so the reaped-retry
    resumes a conversation rather than starting cold; only the pipeline passes one."""
    start = partial(
        client.agent_start,
        name=name,
        kind=kind,
        pane_id=pane_id,
        start_timeout_ms=start_timeout_ms,
        model=model,
        session_id=session_id,
    )
    try:
        start()
        return False
    except (HerdrCliError, OSError, ValueError) as first_error:
        if not _is_agent_name_taken(first_error):
            raise
        try:
            stale = client.sticky_agent_pane(name)
        except HerdrCliError, OSError:
            stale = None
        if stale is None:
            raise
        stale_pane, stale_status = stale
        log.warning(
            "agent name %s is held by a %s agent (pane %s) from a prior run — "
            "force-closing it and retrying start once (issue 051)",
            name,
            stale_status,
            stale_pane,
        )
        client.pane_close(stale_pane)
        start()  # a second collision here is a real failure — let it propagate
        return True


def _wait_for_agent_ready(
    client: HerdrClient, target: str, *, timeout_s: float
) -> tuple[bool, str | None]:
    """Blocks until the agent reports interactive_ready, returning (True, None); once
    timeout_s elapses returns (False, last_error_text). `agent start` returns as soon as the
    process is detected, but the TUI needs another few seconds before typed input is delivered;
    prompting earlier makes the server-side agent.prompt fail (EmptyResponse), which
    prompt_with_watchdog then retries via is_retryable_prompt_error (terminal
    agent_prompt_failed only on exhaustion). Polling errors are swallowed and never escape
    this function — a transiently unreachable server (or a vanished `herdr` binary raising
    OSError) must not abort the wait nor break run_agent's never-raises contract; the last
    error's text accompanies the verdict so an eventual agent_not_interactive failure can be
    attributed to infrastructure rather than a slow agent."""
    deadline = time.monotonic() + timeout_s
    last_error: str | None = None
    while True:
        try:
            if client.agent_interactive_ready(target):
                return True, None
        except (HerdrCliError, OSError) as e:
            last_error = f"{type(e).__name__}: {e}"
        if time.monotonic() >= deadline:
            return False, last_error
        time.sleep(READY_POLL_INTERVAL_S)


def _prompt_agent(client: HerdrClient, task: AgentTask, *, tail_path: Path) -> AgentEnd:
    """Prompt a started agent, wait for it and say how it ended. It reads the screen where
    the verdict needs it and saves it to `tail_path`. Never raises."""
    job, target, prompt = task.job, task.name, task.prompt
    markers = effective_failure_markers(job.failure_markers)

    def quota(
        marker: str, *, status: AgentStatus | None, tail: str, seen: str = ""
    ) -> AgentEnd:
        return AgentEnd(
            "quota",
            status=status,
            reason="quota_exhausted",
            error=f"failure marker matched: {marker!r}{seen}",
            tail=tail,
        )

    try:
        status = prompt_with_watchdog(
            client,
            job_name=target,
            target=target,
            text=prompt,
            timeout_ms=task.timeout_ms,
            markers=markers,
            prompt_text=prompt,
            agent_kind=job.agent_kind,
            # Read at call time so tests can collapse the backoff.
            retry_delays_s=PROMPT_RETRY_DELAYS_S,
        )
    except PromptWatchdogKilled as e:
        # The watchdog saw the marker on two consecutive polls; its own screen text is
        # the tail, so the pane is not read again (failure-reaping §8).
        _save_tail(tail_path, e.screen_text)
        return quota(e.marker, status=None, tail=e.screen_text)
    except Exception as e:
        if not isinstance(e, HerdrCliError | OSError):
            log.exception("%s: prompt failed unexpectedly", target)
        # The wedge case: the prompt was delivered but the agent never settled (e.g. an
        # OpenCode quota modal retry-looping forever), so classify from the screen.
        tail = _capture_visible_tail(client, target, tail_path=tail_path)
        marker = _matched_failure_marker(tail, markers, prompt)
        if marker is not None:
            return quota(marker, status=None, tail=tail)
        return AgentEnd(
            "prompt_error", reason="agent_prompt_failed", error=str(e), tail=tail
        )

    if status == AGENT_STATUS_BLOCKED:
        # Capture a diagnostic tail, since the pane may not survive until a human looks
        # (manual close, host reboot). Uses agent_read_visible (visible source), which
        # succeeds while unsettled/blocked — one read, reused for the scan below.
        tail = _capture_visible_tail(client, target, tail_path=tail_path)
        # A quota wall is not an approval prompt: the agent cannot be unblocked by a
        # human. Only the opencode corpus is known; a marker in our own prompt is inert
        # (the screen echoes it).
        if job.agent_kind == OPENCODE_KIND:
            marker = _matched_failure_marker(tail, markers, prompt)
            if marker is not None:
                return quota(marker, status=status, tail=tail, seen=" (blocked screen)")
        return AgentEnd("blocked", status=status, reason="blocked", tail=tail)

    if status in SETTLED_AGENT_STATUSES:
        # Issue 091: opencode 2's terminal quota screen exists only AFTER the wait returns.
        # Scanned only for a settle with no usable proof file; once it is written the screen
        # is never scanned. opencode only: that is the TUI the screens were captured from.
        if job.agent_kind == OPENCODE_KIND and not has_report(task.proof_path):
            marker, screen = settled_screen_marker(
                client, target=target, markers=markers, prompt_text=prompt
            )
            if marker is not None:
                _save_tail(tail_path, screen)
                # A report can land while the scan reads: it wins.
                if not has_report(task.proof_path):
                    return quota(
                        marker, status=status, tail=screen, seen=" (settled screen)"
                    )
                return AgentEnd("settled", status=status, tail=screen)
        return AgentEnd("settled", status=status)

    # None is a status outside herdr's schema (herdr._extract_status logged the raw value
    # as a warning).
    return AgentEnd(
        "unsettled",
        status=status,
        reason="unsettled_status_unrecognized"
        if status is None
        else ReasonText(f"unsettled_status_{status}"),
    )


def has_report(report_path: Path) -> bool:
    return report_path.exists() and report_path.stat().st_size > 0


def _capture_visible_tail(client: HerdrClient, target: str, *, tail_path: Path) -> str:
    """Best-effort failure-path diagnostic: read the working agent's visible screen via
    agent_read_visible (--source visible; recent-unwrapped is rejected while unsettled), write
    it to `tail_path` when non-empty, and return whatever was read so callers can scan
    it for failure markers without a second read. Never raises."""
    try:
        tail = client.agent_read_visible(target, lines=200)
    except OSError:
        return ""
    _save_tail(tail_path, tail)
    return tail


def _save_tail(tail_path: Path, tail: str) -> None:
    try:
        if tail:
            tail_path.write_text(tail)
    except OSError:
        pass


def _attempt_report_nudge(
    client: HerdrClient, *, target: str, report_path: Path, agent_kind: str
) -> None:
    """One bounded, non-looping follow-up prompt to the same still-open agent for a settled
    idle/done run that produced no (or an empty) $ROUTINE_REPORT — issue 032. Real Pi history
    showed this is usually a free-tier model that did the real work but dropped the prompt's
    final "write the summary" step, not a job misconfiguration; retrying the whole job (issue
    008) isn't safe here because it risks duplicate side effects (e.g. a second review
    comment), so this asks only for the missing report and never repeats the job's original
    (possibly side-effecting) instructions. Raises HerdrCliError/OSError on failure or timeout
    exactly like the initial prompt send — the caller never retries this call; any exception
    here falls straight through to the existing no_report failure path.

    For opencode the nudge's own settle is also not final while background subagents run
    (issue 094), so it drains them too, within the same NUDGE_TIMEOUT_MS budget and
    without the marker scan (a bounded one-shot, not the main wait)."""
    prompt = (
        f"You appear to have finished without writing a summary to {report_path}. "
        "Write one now describing what you did."
    )
    deadline = time.monotonic() + NUDGE_TIMEOUT_MS / 1000
    status = client.agent_prompt_wait(
        target=target, text=prompt, timeout_ms=NUDGE_TIMEOUT_MS
    )
    drain_opencode_background(
        client,
        job_name=target,
        target=target,
        agent_kind=agent_kind,
        status=status,
        deadline=deadline,
    )


def _capture_session_id(client: HerdrClient, target: str) -> str | None:
    """Best-effort: the agent's underlying session id, captured before _close_run_pane closes
    its pane. A human can later resume and inspect the conversation via
    `herdr agent start <name> --kind <kind> --pane <fresh_pane> -- <model_flag> <model> -s
    <session_id>` (same mechanism the pipeline orchestrator uses for its own pl-4->pl-7 reuse,
    docs/pipeline/design.md) — this is what makes "keep the pane open for inspection" no longer
    necessary. Never raises."""
    try:
        return client.agent_session_id(target)
    except Exception as e:  # noqa: BLE001 — best-effort capture must never break run_agent's never-raises contract
        log.warning("could not capture session id for %s: %s", target, e)
        return None


def _close_run_pane(client: HerdrClient, *, job_name: str, pane_id: str) -> None:
    """Best-effort close of THIS run's pane. The pane was created for this very run, so closing it is ours to do — on a post-start failure, leaving it behind would wedge
    every future tick on agent_name_live, because a never-settled agent stays "working" and the
    stale-run reap only touches settled agents (docs/failure-reaping.md §1/§3.1); on a
    successful or no-report settle, closing it eagerly (rather than deferring to the next run's
    stale-pane reap) is what pane-lifecycle v2 for routine jobs relies on — see
    _capture_session_id for how inspection still works without the pane staying open. Never
    raises — mirrors run_agent's contract."""
    try:
        client.pane_close(pane_id)
    except Exception as e:  # noqa: BLE001 — best-effort close must never break run_agent's never-raises contract
        log.warning("%s: could not close run pane %s: %s", job_name, pane_id, e)


def _best_effort_tmp_diagnosis(tail_path: Path) -> TmpDiagnosis | None:
    """Best-effort /tmp diagnosis appended to the tail file. Returns None on total failure
    so the recorded diagnosis stays clean."""
    try:
        diagnosis = diagnose_tmp()
        # Append diagnosis to the tail file for post-mortem visibility.
        try:
            tail_path.parent.mkdir(parents=True, exist_ok=True)
            with tail_path.open("a") as f:
                f.write("\n--- /tmp diagnosis ---\n")
                f.write(f"tmp_full: {diagnosis.get('tmp_full', False)}\n")
                if diagnosis.get("df_tmp"):
                    f.write(f"df -h /tmp:\n{diagnosis['df_tmp']}\n")
                if diagnosis.get("du_tmp"):
                    f.write(f"du summary:\n{diagnosis['du_tmp']}\n")
        except OSError:
            pass
        return diagnosis
    except Exception:  # noqa: BLE001
        return None
