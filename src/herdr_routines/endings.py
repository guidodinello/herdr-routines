"""How a run ends (issue 113).

An ending is the one history row that closes a run, followed by at most one message, the
row first: a row records what happened, not that a message arrived. No error from sending a
message leaves this module.

A failure that lasts is told once while it lasts: the quota wall of a gated job, its
repository or GitHub out of reach, and launches that start no agent, are told by the first
run that meets one, then once a day, until another run of the job finishes (for the
launches, one that started a worker). So is what keeps raising in one, and an event
poll's outage, until a poll that answered is recorded. A run a person asked for always
tells.

`Run.end` closes a run. `Run.progress` reports on one PR, target or event of a run and
`Run.fall_back` hands a run to another model, so neither closes it. What never became a
run has its own functions: `poll_failed`, `poll_answered` and `pass_over`, and
`end_unexpected` closes whatever raised. No ending schedules a retry: the tick does that
after the dispatch, from the row.
"""

from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Final, Literal, assert_never

from logger import get_logger

from herdr_routines import verify
from herdr_routines.auto_fix import QUOTA_WALL_MEMORY
from herdr_routines.config import Job
from herdr_routines.dispatch_common import Occurrence
from herdr_routines.herdr import HerdrClient
from herdr_routines.history import (
    PERSON_TRIGGERS,
    TERMINAL_STATES,
    TRIGGER_CRON,
    HistoryExtra,
    HistoryRecord,
    HistoryState,
    append,
    read_job,
)
from herdr_routines.reasons import NotifyKind, Reason, ReasonText, rule
from herdr_routines.retry import TICK_INTERVAL_SECONDS, event_of
from herdr_routines.runner import make_run_id
from herdr_routines.schedule import is_progress, open_run

log = get_logger(__name__)

EndState = Literal["done", "failed", "skipped", "interrupted_unknown"]

# A skip says nothing unless its reason's rule, or the caller, gives it a kind.
_STATE_KINDS: Final[Mapping[EndState, NotifyKind]] = {
    "done": "success",
    "failed": "failure",
    "interrupted_unknown": "failure",
}
_SOUNDS: Final[Mapping[NotifyKind, str]] = {
    "success": "done",
    "finding": "done",
    "failure": "request",
    "progress": "none",
}


@dataclass(frozen=True, slots=True)
class Notice:
    """What a message says beyond the default `herdr-routines: <job> <state>` and the
    reason."""

    # Replaces "<state>" in the title.
    headline: str | None = None
    body: str | None = None
    kind: NotifyKind | None = None
    # What a run whose row has no reason of its own failed of, when that was one thing and
    # there is nothing else to say about it: see `_LASTING`.
    cause: Reason | None = None


_DEFAULT_NOTICE: Final = Notice()

# Failures told once while they last. Each group is one outage: switching between its
# reasons does not start a new one.
_LASTING: Final[tuple[frozenset[Reason | ReasonText], ...]] = (
    frozenset({"quota_exhausted"}),
    # The run could not reach its repository or GitHub.
    frozenset(
        {
            "clone_failed",
            "repo_sync_failed",
            "repo_detection_failed",
            "pr_list_failed",
            "gh_auth_missing",
        }
    ),
    # A launch failed and no agent started in the whole run (issue 121).
    frozenset({"launch_failed"}),
)


# Reasons whose row names a tree with uncommitted changes in `worktree_path`.
_DIRTY_REASONS: Final = frozenset(
    {"worktree_reuse_not_clean", verify.REASON_LEFT_UNCOMMITTED}
)


def edits_left_in(record: HistoryRecord) -> str | None:
    """The tree whose uncommitted changes this row reported. A row written before the
    `edits_left_in` key names it in `worktree_path`, under a dirty-tree reason."""
    extra = record.extra or {}
    path = extra.get("edits_left_in")
    if path is None and extra.get("reason") in _DIRTY_REASONS:
        path = extra.get("worktree_path")
    return path if isinstance(path, str) else None


def already_told_of_edits(history_path: Path, job_name: str, tree: str) -> bool:
    """Whether the latest row about `tree` reported it dirty, so that finding it dirty
    again is not news. A run there since that left it clean makes it news again. Ask before
    writing the row that reports it."""
    for record in reversed(read_job(history_path, job_name)):
        extra = record.extra or {}
        if tree in (extra.get("worktree_path"), extra.get("edits_left_in")):
            return edits_left_in(record) is not None
    return False


# What lasts is told again a day later. "A day" is one tick short of 24 hours, so that a
# timer that fires a few seconds early does not skip a day. A nightly job that starts more
# than five minutes earlier than the night before is told the night after.
_REMIND_AFTER: Final = QUOTA_WALL_MEMORY - timedelta(seconds=TICK_INTERVAL_SECONDS)


def _due_to_tell(outcomes: Iterable[datetime | None], *, now: datetime) -> bool:
    """Whether a failure that lasts is news again. `outcomes` is a job's history in order:
    when the failure was met, or None for what shows it over. The first of a streak
    tells, then the first in each following `_REMIND_AFTER`."""
    told: datetime | None = None
    for at in outcomes:
        if at is None:
            told = None
        elif told is None or at - told >= _REMIND_AFTER:
            told = at
    return told is None or now - told >= _REMIND_AFTER


def _told_recently(
    records: list[HistoryRecord],
    group: frozenset[Reason | ReasonText],
    *,
    run_id: str,
    now: datetime,
) -> bool:
    """Whether an earlier run already told of the failure run `run_id` met.

    Runs that met it, one finished run after another, are one streak: skips, waits and
    event polls do not break it, any other finished run does. For launches that start no
    agent, a finished run that started no worker does not break it either. Its first run
    tells, then the first one in each following `_REMIND_AFTER`. A run a person asked for
    always tells, and the quiet time starts again from it."""
    asked = {
        r.run_id
        for r in records
        if r.state == "running" and (r.extra or {}).get("trigger") in PERSON_TRIGGERS
    }
    if run_id in asked:
        return False
    # What a run told is in the row that ended it. Its message also names two reasons of a
    # single PR or event: the wall one of its workers hit, which counts here from that
    # worker's row, and the last launch that failed, which counts only when it is what the
    # run ended with.
    met = {
        r.run_id
        for r in records
        if (reason := (r.extra or {}).get("reason")) in group
        and (reason == "quota_exhausted" or not is_progress(r))
    }

    def outcomes() -> Iterator[datetime | None]:
        for record in records:
            # A row without a run_id is an event poll, not a run. A row about one PR or
            # event ends none, so a run with nothing else told nobody of this.
            if (
                record.state not in ("done", "failed")
                or record.run_id in (None, run_id)
                or is_progress(record)
            ):
                continue
            # A run between two launches starts nothing, because its targets wait, so it
            # does not show that launches work again.
            if (
                "launch_failed" in group
                and record.run_id not in met
                and not (record.extra or {}).get("dispatched")
            ):
                continue
            # A person was told whatever the streak, so it starts again from there.
            if record.run_id in asked:
                yield None
            yield record.ts if record.run_id in met else None

    return not _due_to_tell(outcomes(), now=now)


@dataclass(frozen=True, slots=True)
class EventRef:
    """The polled event a progress row is about."""

    id: str
    number: int


@dataclass(frozen=True, slots=True)
class PrRef:
    """The PR a progress row is about; a review target also has its repo and key."""

    number: int
    repo: str | None = None
    target_key: str | None = None


def _send(client: HerdrClient, title: str, *, body: str | None, sound: str) -> None:
    try:
        client.notification_show(title, body=body, sound=sound)
    except Exception as e:  # noqa: BLE001 — the row is written; see the module docstring
        log.warning("%s: notification failed: %s", title, e)


def _notify_gate(job: Job, kind: NotifyKind) -> bool:
    """Whether a `job.notify_policy`-governed notification of *kind* should actually be
    sent (issue 009). *kind* is one of:

    - "failure": the job's own dispatch ended in a terminal failure this tick (setup
      errors, a gate whose fix agent could not resolve it, a max-attempts cap reached).
    - "finding": the job completed without a terminal failure but surfaced something
      worth knowing about even so — a gated job's checks found something and the fix
      agent resolved it, or a plain routine needed its `fallback_model` retry.
    - "success": a clean terminal outcome with nothing notable (checks passed on the
      first try, a plain routine finished with its primary model, a pr-target gate
      enumerated nothing eligible).
    - "progress": news only "always" wants. Today that is one case, a routine whose
      selector found no target (`no_target`). A spent PR is not one: it is a "failure",
      reported once (issue 105).

    The four policy values form a strict hierarchy, each a subset of the last:
    "on-failure" (notify only on "failure") subset of "on-finding" (adds "finding")
    subset of "terminal" (default — adds "success", i.e. every terminal outcome, which
    is exactly the pre-issue-009 behavior: one notification per run, done or failed,
    never a mid-run progress ping — see the issue's acceptance criteria: "defaulting to
    a single terminal-state notification") subset of "always" (adds "progress" too —
    the full pre-issue-009-job per-tick pinginess some jobs opted into but the issue
    says an unattended overnight run should no longer get by default).

    Deliberately excludes `on_missed`-triggered notifications: that is its own
    pre-existing per-job opt-in (`Job.on_missed`) and stays orthogonal here so
    existing jobs.d/ configs that already set `on_missed: notify` keep exactly their
    current behavior regardless of `notify_policy`."""
    if job.notify_policy == "always":
        return True
    if job.notify_policy == "terminal":
        return kind != "progress"
    if job.notify_policy == "on-finding":
        return kind in ("failure", "finding")
    if job.notify_policy == "on-failure":
        return kind == "failure"
    assert_never(job.notify_policy)


def _tell(
    job: Job,
    client: HerdrClient,
    kind: NotifyKind,
    headline: str,
    body: str | None,
) -> None:
    """Send one message, if the job's `notify_policy` wants this kind."""
    if _notify_gate(job, kind):
        title = f"herdr-routines: {job.name} {headline}"
        _send(client, title, body=body, sound=_SOUNDS[kind])


def _row_extra(
    facts: HistoryExtra | None,
    reason: Reason | ReasonText | None,
    error: str | None,
) -> HistoryExtra:
    """A row's `extra`: the caller's facts as they are, and nothing that is absent."""
    extra = HistoryExtra()
    if facts is not None:
        extra.update(facts)
    if reason is not None:
        extra["reason"] = reason
    if error is not None:
        extra["error"] = error
    return extra


def _write(
    job: Job,
    history_path: Path,
    *,
    now: datetime,
    state: HistoryState,
    run_id: str | None,
    extra: HistoryExtra,
) -> None:
    append(
        history_path,
        HistoryRecord.new(
            ts=now, job=job.name, state=state, run_id=run_id, extra=extra
        ),
    )


@dataclass(frozen=True, slots=True)
class Run:
    """One run of a job, from its dispatch to its end."""

    job: Job
    history_path: Path
    client: HerdrClient
    now: datetime
    # The run_id, the trigger and the event it came from.
    occurrence: Occurrence

    def _stamp(self, extra: HistoryExtra) -> None:
        """A row with a trigger ends a run; see `schedule.is_progress`."""
        extra["trigger"] = self.occurrence.extra.get("trigger") or TRIGGER_CRON
        extra.update(event_of(self.occurrence.extra))

    def _row(self, state: HistoryState, extra: HistoryExtra) -> None:
        _write(
            self.job,
            self.history_path,
            now=self.now,
            state=state,
            # Empty for a stale run whose `running` record has none.
            run_id=self.occurrence.run_id or None,
            extra=extra,
        )

    def _told_lately(self, cause: Reason | ReasonText | None) -> bool:
        """Only a gated job's failures are told once: it runs every few minutes."""
        group = next((g for g in _LASTING if cause in g), None)
        if group is None or self.job.kind != "gated":
            return False
        return _told_recently(
            read_job(self.history_path, self.job.name),
            group,
            run_id=self.occurrence.run_id,
            now=self.now,
        )

    def end(
        self,
        state: EndState,
        reason: Reason | ReasonText | None = None,
        *,
        error: str | None = None,
        report: Path | None = None,
        facts: HistoryExtra | None = None,
        notice: Notice = _DEFAULT_NOTICE,
        summary: str | None = None,
    ) -> tuple[str, bool]:
        """End the run: one row, then at most one message. Returns the (summary line,
        failed) pair a flow returns. Call it once, last.

        The row always carries the run_id and the trigger, and the event if there is one.
        Raises ValueError if `facts` has a `pr_number` (that is `progress`), OSError if
        history cannot be written; then nobody was told."""
        if facts is not None and "pr_number" in facts:
            raise ValueError("a row about one PR does not end a run: use progress")
        extra = _row_extra(facts, reason, error)
        if report is not None:
            extra["report"] = str(report)
        self._stamp(extra)
        self._row(state, extra)

        word = "failed" if state == "interrupted_unknown" else state
        kind = notice.kind or rule(reason).kind or _STATE_KINDS.get(state)
        if kind is not None and not self._told_lately(notice.cause or reason):
            body = notice.body
            if body is None and state != "done":
                body = reason or "unknown"
            _tell(self.job, self.client, kind, notice.headline or word, body)
        if summary is None:
            summary = f"{self.job.name}: {word}"
            if state != "done" and reason is not None:
                summary += f" ({reason})"
        return summary, state in ("failed", "interrupted_unknown")

    def progress(
        self,
        about: PrRef | EventRef,
        state: EndState,
        reason: Reason | ReasonText | None = None,
        *,
        error: str | None = None,
        facts: HistoryExtra | None = None,
        edits_left_in: str | None = None,
        notice: Notice | None = None,
    ) -> None:
        """Record what happened to one PR, target or event. Never ends the run: the row
        names its subject and has no trigger. Sends nothing without a `notice`, which is
        told as a failure unless it says otherwise.

        Raises ValueError if `facts` has a `trigger`, OSError if history cannot be
        written."""
        if facts is not None and "trigger" in facts:
            raise ValueError("a row with a trigger ends a run: use end")
        # The subject goes first: it is what a reader of the file looks for.
        if isinstance(about, EventRef):
            extra = HistoryExtra(event_id=about.id, event_number=about.number)
        else:
            extra = HistoryExtra(pr_number=about.number)
            if about.repo is not None:
                extra["repo"] = about.repo
            if about.target_key is not None:
                extra["target_key"] = about.target_key
        extra.update(_row_extra(facts, reason, error))
        if edits_left_in is not None:
            extra["edits_left_in"] = edits_left_in
        self._row(state, extra)
        if notice is not None:
            _tell(
                self.job,
                self.client,
                notice.kind or "failure",
                notice.headline or state,
                notice.body or reason,
            )

    def fall_back(self, *, facts: HistoryExtra) -> Run:
        """A routine's first attempt hit the quota wall and another model takes over: write
        its `failed` / `quota_exhausted` row and the `running` record of the fallback, and
        return the fallback's Run, which has a run_id of its own. Sends nothing: the
        fallback's end does."""
        failed = _row_extra(facts, "quota_exhausted", None)
        self._stamp(failed)
        self._row("failed", failed)

        fallback = replace(
            self,
            occurrence=Occurrence(
                make_run_id(f"{self.job.name}-fallback", self.now),
                self.occurrence.extra,
            ),
        )
        running = HistoryExtra(
            reason="fallback_retry", primary_run_id=self.occurrence.run_id
        )
        attempt = self.occurrence.extra.get("attempt")
        max_retries = self.occurrence.extra.get("max_retries")
        retried_from = self.occurrence.extra.get("retried_from_run_id")
        if attempt is not None:
            running["attempt"] = attempt
        if max_retries is not None:
            running["max_retries"] = max_retries
        if retried_from is not None:
            running["retried_from_run_id"] = retried_from
        fallback._stamp(running)
        fallback._row("running", running)
        return fallback


def poll_failed(
    job: Job,
    history_path: Path,
    *,
    client: HerdrClient,
    now: datetime,
    reason: Reason,
    error: str,
    polls: Sequence[datetime | None],
    facts: HistoryExtra,
) -> tuple[str, bool]:
    """Record an event poll that got no answer. `polls` is the job's earlier ones: when
    each failed, or None for one that answered. An outage is told once while it lasts,
    then daily. A poll is not a run, so its row has no run_id."""
    _write(
        job,
        history_path,
        now=now,
        state="failed",
        run_id=None,
        extra=_row_extra(facts, reason, error),
    )
    if _due_to_tell(polls, now=now):
        _tell(job, client, "failure", "failed", reason)
    return f"{job.name}: failed ({reason})", True


def poll_answered(
    job: Job,
    history_path: Path,
    *,
    now: datetime,
    facts: HistoryExtra,
) -> None:
    """Record an event poll that got an answer and started nothing. Sends nothing."""
    _write(
        job,
        history_path,
        now=now,
        state="done",
        run_id=None,
        extra=_row_extra(facts, None, None),
    )


def pass_over(
    job: Job,
    history_path: Path,
    *,
    client: HerdrClient,
    now: datetime,
    state: Literal["skipped", "missed"],
    reason: Reason,
    trigger: str | None = None,
    run_id: str | None = None,
    facts: HistoryExtra | None = None,
) -> None:
    """Record an occurrence that got no run. The only message is `on_missed`'s, for an
    occurrence outside its catch-up window."""
    extra = _row_extra(facts, reason, None)
    if trigger is not None:
        extra["trigger"] = trigger
    _write(job, history_path, now=now, state=state, run_id=run_id, extra=extra)
    # Stays outside `notify_policy` (see `_notify_gate`).
    if reason == "outside_catch_up_window" and job.on_missed == "notify":
        _send(
            client,
            f"herdr-routines: {job.name} missed",
            body="outside catch-up window",
            sound="request",
        )


def _has_ended(records: list[HistoryRecord], run_id: str, *, since: datetime) -> bool:
    """Whether the run wrote its ending at or after `since`. An older one is an earlier
    pass's: a cron run that a busy checkout ended is served again under the same run_id."""
    return any(
        r.run_id == run_id
        and r.ts >= since
        and r.state in TERMINAL_STATES
        and not is_progress(r)
        for r in records
    )


def _started(records: list[HistoryRecord]) -> set[str]:
    """The run_ids that wrote a `running` row."""
    return {r.run_id for r in records if r.state == "running" and r.run_id is not None}


def _raises(
    records: list[HistoryRecord], *, always_told: set[str]
) -> Iterator[datetime | None]:
    """The raises of a job and the runs that finished, for `_due_to_tell`. A raise of a
    run in `always_told` was told whatever the streak, so it ends one."""
    for record in records:
        unexpected = (record.extra or {}).get("reason") == "unexpected_error"
        if unexpected and record.run_id not in always_told:
            yield record.ts
        elif (
            record.run_id is not None
            and record.state in ("done", "failed", "interrupted_unknown")
            and not is_progress(record)
        ):
            yield None


def _record_unexpected(
    job: Job,
    history_path: Path,
    *,
    now: datetime,
    error: Exception,
    occurrence: Occurrence | None,
    holds_job_lock: bool,
) -> bool:
    """Write `end_unexpected`'s row, if one is due. Returns whether to tell: always for a
    run a person asked for, and for one with a `running` row unless the job is gated, else
    by `_due_to_tell`."""
    records = read_job(history_path, job.name)
    run = open_run(records)
    own = None if occurrence is None else occurrence.run_id
    # An open run this call may close: its lock is ours and it was opened at or after
    # `now`. It can be a fallback with a run_id of its own.
    held = run.run_id if holds_job_lock and run and run.ts >= now else None

    # A pipeline's `running` record is written only after `systemd-run` accepted the unit,
    # so an open pipeline run has a started unit, which ends it.
    if job.kind == "pipeline" and run and run.run_id and run.run_id in (own, held):
        log.warning("%s: leaving run %s open: its unit ends it", job.name, run.run_id)
        return False
    if held is None and own is not None and _has_ended(records, own, since=now):
        log.warning("%s: run %s had already ended", job.name, own)
        return False

    extra = HistoryExtra(reason="unexpected_error", error=repr(error))
    # Without a trigger the row counts as a scheduled run. Outside a dispatch that is
    # wanted: the occurrence is consumed, so a cron job does not raise every tick.
    trigger = None if occurrence is None else occurrence.extra.get("trigger")
    if trigger is not None:
        extra["trigger"] = trigger
    # A gated job runs every few minutes, so what keeps raising is told once a day.
    always_told = set() if job.kind == "gated" else _started(records)
    tell = (
        trigger in PERSON_TRIGGERS
        or (held or own) in always_told
        or _due_to_tell(_raises(records, always_told=always_told), now=now)
    )
    _write(
        job,
        history_path,
        now=now,
        state="failed",
        run_id=held or own,
        extra=extra,
    )
    return tell


def end_unexpected(
    job: Job,
    history_path: Path,
    *,
    client: HerdrClient,
    now: datetime,
    error: Exception,
    occurrence: Occurrence | None,
    holds_job_lock: bool,
) -> str:
    """End a run that raised. `occurrence` is None when the raise came before any dispatch.
    Never raises, and still tells somebody when history cannot be written. Returns the
    summary line."""
    try:
        tell = _record_unexpected(
            job,
            history_path,
            now=now,
            error=error,
            occurrence=occurrence,
            holds_job_lock=holds_job_lock,
        )
    except Exception as e:  # noqa: BLE001 — see docstring
        log.warning("%s: could not record unexpected failure: %s", job.name, e)
        tell = True
    if tell:
        _tell(job, client, "failure", "failed", "unexpected_error")
    return f"{job.name}: failed (unexpected_error)"
