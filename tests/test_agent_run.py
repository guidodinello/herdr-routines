"""`agent_run`'s interface (issue 109): one agent in one pane, from start to close.

The fake records every herdr call in order, so a test can say what was done to the pane as
well as what `run_agent` reported.
"""

from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any, cast

import pytest

from herdr_routines import agent_run
from herdr_routines.agent_run import (
    FALLBACK_PREAMBLE,
    AgentEnd,
    AgentTask,
    KeepPane,
    NewTab,
    NewWorktree,
    Started,
    StartFailed,
    not_ready_message,
    run_agent,
    run_agent_with_fallback,
    start_agent,
)
from herdr_routines.config import Job
from herdr_routines.herdr import HerdrClient, HerdrCliError, PromptWatchdogKilled

WALL = "Free usage exceeded"


class FakeHerdr:
    """HerdrClient as far as `agent_run` uses it. `status` is what the prompt settles on,
    or the error it raises; `screen` is what the pane shows. `polls` are the screens the
    watchdog reads while the prompt is out, and `rejections` fail that many prompts first."""

    def __init__(
        self,
        status: str | None | BaseException = "idle",
        *,
        screen: str = "",
        writes: Path | None = None,
        ready: tuple[bool | BaseException, ...] = (True,),
        start_errors: tuple[BaseException, ...] = (),
        holder: tuple[str, str] | None = None,
        pane_error: BaseException | None = None,
        polls: tuple[str, ...] = (),
        rejections: int = 0,
        on_read: Callable[[], object] | None = None,
        read_error: BaseException | None = None,
        session_error: BaseException | None = None,
        close_error: BaseException | None = None,
    ) -> None:
        self.status = status
        self.screen = screen
        self.writes = writes
        self.ready = list(ready)
        self.start_errors = list(start_errors)
        self.holder = holder
        self.pane_error = pane_error
        self.polls = polls
        self.rejections = rejections
        self.on_read = on_read
        self.read_error = read_error
        self.session_error = session_error
        self.close_error = close_error
        self.calls: list[str] = []
        self.opened: list[tuple[str, dict[str, Any]]] = []
        self.closed: list[str] = []
        self.started: list[dict[str, Any]] = []
        self.prompts: list[str] = []
        self.timeouts: list[int] = []
        self.read_lines: list[int] = []

    def _open(self, how: str, **kwargs: Any) -> str:
        self.calls.append(how)
        if self.pane_error is not None:
            raise self.pane_error
        self.opened.append((how, kwargs))
        return "w1:p1"

    def tab_create(self, **kwargs: Any) -> str:
        return self._open("tab_create", **kwargs)

    def worktree_create(self, **kwargs: Any) -> str:
        return self._open("worktree_create", **kwargs)

    def agent_start(self, **kwargs: Any) -> None:
        self.calls.append("agent_start")
        self.started.append(kwargs)
        if self.start_errors:
            raise self.start_errors.pop(0)

    def sticky_agent_pane(self, name: str) -> tuple[str, str] | None:
        return self.holder

    def agent_interactive_ready(self, target: str) -> bool:
        self.calls.append("ready")
        answer = self.ready.pop(0) if len(self.ready) > 1 else self.ready[0]
        if isinstance(answer, BaseException):
            raise answer
        return answer

    def agent_prompt_wait_with_watchdog(self, **kwargs: Any) -> str | None:
        self.calls.append("prompt")
        self.prompts.append(kwargs["text"])
        self.timeouts.append(kwargs["timeout_ms"])
        if self.rejections:
            self.rejections -= 1
            raise _rejected()
        for screen in self.polls:
            marker = kwargs["on_poll"](screen)
            if marker is not None:
                raise PromptWatchdogKilled("killed", marker=marker, screen_text=screen)
        if isinstance(self.status, BaseException):
            raise self.status
        if self.writes is not None:
            self.writes.write_text("done")
        return self.status

    def agent_prompt_wait(self, **kwargs: Any) -> str:
        self.calls.append("nudge")
        return "idle"

    def agent_read_visible(self, target: str, *, lines: int = 200) -> str:
        self.calls.append("read_screen")
        self.read_lines.append(lines)
        if self.on_read is not None:
            self.on_read()
        if self.read_error is not None:
            raise self.read_error
        return self.screen

    def agent_session_id(self, target: str) -> str:
        self.calls.append("session_id")
        if self.session_error is not None:
            raise self.session_error
        return "ses_1"

    def pane_close(self, pane_id: str) -> None:
        self.calls.append("close")
        if self.close_error is not None:
            raise self.close_error
        self.closed.append(pane_id)


def _rejected() -> HerdrCliError:
    """A provably early rejection, as herdr answers while the agent is still starting."""
    return HerdrCliError(
        "EmptyResponse",
        exit_code=1,
        error_body={"error": {"code": "empty_response", "message": "EmptyResponse"}},
    )


def _settle_timeout() -> HerdrCliError:
    return HerdrCliError(
        "timed out waiting for agent status",
        exit_code=1,
        error_body={"error": {"code": "timeout", "message": "timed out"}},
    )


def _job(tmp_path: Path, **overrides: Any) -> Job:
    job = Job(
        name="a",
        enabled=True,
        cron="0 3 * * *",
        repo=tmp_path,
        workspace="worktree",
        base="main",
        agent_kind="opencode",
        model=None,
        prompt="",
        timeout_ms=60_000,
        start_timeout_ms=10,
        catch_up_minutes=120,
        timezone="UTC",
        on_missed="log",
    )
    return replace(job, **overrides)


def _task(tmp_path: Path, **overrides: Any) -> AgentTask:
    task = AgentTask(
        job=_job(tmp_path),
        name="rt-a",
        place=NewTab(tmp_path, "rt-a"),
        prompt="do the thing",
        proof_path=tmp_path / "proof.md",
        tail_id="a-1",
        timeout_ms=5_000,
    )
    return replace(task, **overrides)


def _run(client: FakeHerdr, task: AgentTask) -> AgentEnd:
    return run_agent(cast(HerdrClient, client), task)


def _tail(tmp_path: Path) -> Path:
    return tmp_path / "a-1.tail.txt"


@pytest.fixture(autouse=True)
def _no_waits(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(agent_run, "READY_POLL_INTERVAL_S", 0.0)
    monkeypatch.setattr(agent_run, "PROMPT_RETRY_DELAYS_S", ())


# -- how an end is named --------------------------------------------------------------


@pytest.mark.parametrize(
    ("client", "kind", "reason", "status"),
    [
        pytest.param(FakeHerdr("idle"), "settled", None, "idle", id="idle"),
        pytest.param(FakeHerdr("done"), "settled", None, "done", id="done"),
        pytest.param(FakeHerdr("blocked"), "blocked", "blocked", "blocked", id="blk"),
        pytest.param(
            FakeHerdr("blocked", screen=WALL),
            "quota",
            "quota_exhausted",
            "blocked",
            id="blocked_on_wall",
        ),
        pytest.param(
            FakeHerdr("working"),
            "unsettled",
            "unsettled_status_working",
            "working",
            id="working",
        ),
        pytest.param(
            FakeHerdr(None),
            "unsettled",
            "unsettled_status_unrecognized",
            None,
            id="unrecognized",
        ),
        pytest.param(
            FakeHerdr(PromptWatchdogKilled("x", marker=WALL, screen_text=WALL)),
            "quota",
            "quota_exhausted",
            None,
            id="killed_on_wall",
        ),
        pytest.param(
            FakeHerdr(HerdrCliError("x", exit_code=124), screen=WALL),
            "quota",
            "quota_exhausted",
            None,
            id="timed_out_on_wall",
        ),
        pytest.param(
            FakeHerdr(RuntimeError("agent crashed")),
            "prompt_error",
            "agent_prompt_failed",
            None,
            id="prompt_raises",
        ),
        pytest.param(
            FakeHerdr(pane_error=OSError("no herdr")),
            "no_pane",
            "pane_creation_failed",
            None,
            id="no_pane",
        ),
        pytest.param(
            FakeHerdr(start_errors=(ValueError("bad model"),)),
            "start_failed",
            "agent_start_failed",
            None,
            id="start_raises",
        ),
        pytest.param(
            FakeHerdr(ready=(False,)),
            "not_ready",
            "agent_not_interactive",
            None,
            id="never_ready",
        ),
    ],
)
def test_run_agent_says_how_the_agent_ended(
    tmp_path: Path,
    client: FakeHerdr,
    kind: str,
    reason: str | None,
    status: str | None,
) -> None:
    end = _run(client, _task(tmp_path))

    assert (end.kind, end.reason, end.status) == (kind, reason, status)
    assert end.finished is (status in ("idle", "done"))


def test_a_rejected_prompt_carries_the_error(tmp_path: Path) -> None:
    end = _run(FakeHerdr(RuntimeError("agent crashed")), _task(tmp_path))

    assert end.error == "agent crashed"
    assert end.session_id is None


@pytest.mark.parametrize(
    "error",
    [
        _settle_timeout(),
        HerdrCliError("herdr ran past its grace", exit_code=124),
        HerdrCliError("unexpected herdr agent response shape: {}", exit_code=0),
        HerdrCliError("flat", exit_code=1, error_body={"error": "timeout"}),
    ],
    ids=["settle_timeout", "wrapper_timeout", "answered_oddly", "flat_body"],
)
def test_an_ambiguous_delivery_is_never_resent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: HerdrCliError
) -> None:
    monkeypatch.setattr(agent_run, "PROMPT_RETRY_DELAYS_S", (0.0, 0.0))
    client = FakeHerdr(error)

    end = _run(client, _task(tmp_path))

    assert end.kind == "prompt_error"
    assert client.prompts == ["do the thing"]


@pytest.mark.parametrize(
    ("rejections", "kind", "deliveries"),
    [(1, "settled", 2), (99, "prompt_error", 3)],
    ids=["retried", "retries_spent"],
)
def test_an_early_rejection_is_retried(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    rejections: int,
    kind: str,
    deliveries: int,
) -> None:
    monkeypatch.setattr(agent_run, "PROMPT_RETRY_DELAYS_S", (0.0, 0.0))
    client = FakeHerdr(rejections=rejections)

    end = _run(client, _task(tmp_path))

    assert end.kind == kind
    assert len(client.prompts) == deliveries


def test_the_agent_is_prompted_only_once_it_is_ready(tmp_path: Path) -> None:
    """Prompting ~3s after `agent start` failed server-side on the Pi (2026-08-22)."""
    client = FakeHerdr(ready=(False, True))

    _run(client, _task(tmp_path, job=_job(tmp_path, start_timeout_ms=1_000)))

    assert client.calls[2:5] == ["ready", "ready", "prompt"]


def test_the_time_limit_is_the_tasks_not_the_jobs(tmp_path: Path) -> None:
    client = FakeHerdr()

    _run(client, _task(tmp_path, timeout_ms=1_234))

    assert client.timeouts == [1_234]


# -- where the agent runs -------------------------------------------------------------


def test_a_new_worktree_is_created_with_the_pane(tmp_path: Path) -> None:
    client = FakeHerdr()
    place = NewWorktree(tmp_path, "auto/a-1", "main", "a")

    _run(client, _task(tmp_path, place=place))

    assert client.opened == [
        (
            "worktree_create",
            {"cwd": str(tmp_path), "branch": "auto/a-1", "base": "main", "label": "a"},
        )
    ]


# -- what happens to the pane ----------------------------------------------------------

_ENDS = {
    "settled": lambda: FakeHerdr("idle"),
    "blocked": lambda: FakeHerdr("blocked"),
    "blocked_on_wall": lambda: FakeHerdr("blocked", screen=WALL),
    "settled_on_wall": lambda: FakeHerdr("idle", screen=WALL),
    "unknown": lambda: FakeHerdr("unknown"),
    "working": lambda: FakeHerdr("working"),
    "killed_on_wall": lambda: FakeHerdr(
        PromptWatchdogKilled("x", marker=WALL, screen_text=WALL)
    ),
    "prompt_raises": lambda: FakeHerdr(RuntimeError("crash")),
}
_LEFT_OPEN: dict[KeepPane, set[str]] = {
    "never": set(),
    "for_a_person": {"blocked", "unknown"},
    "once_settled": {
        "blocked",
        "unknown",
        "settled",
        "blocked_on_wall",
        "settled_on_wall",
    },
}


@pytest.mark.parametrize("keep_pane", sorted(_LEFT_OPEN))
@pytest.mark.parametrize("end_name", sorted(_ENDS))
def test_keep_pane_decides_which_panes_stay_open(
    tmp_path: Path, keep_pane: KeepPane, end_name: str
) -> None:
    client = _ENDS[end_name]()

    end = _run(client, _task(tmp_path, keep_pane=keep_pane))

    left_open = end_name in _LEFT_OPEN[keep_pane]
    assert client.closed == ([] if left_open else ["w1:p1"])
    # A session id is only worth reading for a pane that closes on a prompted agent.
    has_session = not left_open and end_name != "prompt_raises"
    assert end.session_id == ("ses_1" if has_session else None)


def test_the_screen_is_saved_before_the_session_id_is_read_and_the_pane_closed(
    tmp_path: Path,
) -> None:
    client = FakeHerdr("working", screen="stuck")

    end = _run(client, _task(tmp_path))

    assert client.calls[-3:] == ["read_screen", "session_id", "close"]
    assert client.read_lines == [200]
    assert _tail(tmp_path).read_text() == "stuck"
    assert end.tail == ""


def test_an_unknown_status_left_open_for_a_person_saves_no_screen(
    tmp_path: Path,
) -> None:
    _run(FakeHerdr("unknown", screen="?"), _task(tmp_path, keep_pane="for_a_person"))

    assert not _tail(tmp_path).exists()


# -- the proof file -------------------------------------------------------------------


def test_a_written_proof_stops_the_settled_screen_scan(tmp_path: Path) -> None:
    client = FakeHerdr("idle", screen=WALL, writes=tmp_path / "proof.md")

    end = _run(client, _task(tmp_path))

    assert end.kind == "settled"


@pytest.mark.parametrize("content", [None, ""], ids=["missing", "empty"])
def test_a_settled_screen_with_the_wall_and_no_proof_is_a_quota_wall(
    tmp_path: Path, content: str | None
) -> None:
    if content is not None:
        (tmp_path / "proof.md").write_text(content)

    end = _run(FakeHerdr("idle", screen=WALL), _task(tmp_path))

    assert (end.kind, end.finished) == ("quota", True)
    assert end.error is not None and "(settled screen)" in end.error
    assert _tail(tmp_path).read_text() == WALL


def test_an_empty_marker_list_scans_nothing(tmp_path: Path) -> None:
    task = _task(tmp_path, job=_job(tmp_path, failure_markers=()))

    end = _run(FakeHerdr("idle", screen=WALL), task)

    assert end.kind == "settled"


def test_an_agent_that_settled_without_its_proof_is_asked_once(tmp_path: Path) -> None:
    client = FakeHerdr("idle")

    end = _run(client, _task(tmp_path, nudge=True))

    assert end.nudged is True
    assert client.calls.count("nudge") == 1


@pytest.mark.parametrize(
    "client",
    [FakeHerdr("blocked"), FakeHerdr("idle", screen=WALL)],
    ids=["blocked", "wall"],
)
def test_no_nudge_for_an_agent_that_cannot_answer(
    tmp_path: Path, client: FakeHerdr
) -> None:
    end = _run(client, _task(tmp_path, nudge=True))

    assert end.nudged is False
    assert "nudge" not in client.calls


# -- starting -------------------------------------------------------------------------


def _name_taken() -> HerdrCliError:
    return HerdrCliError(
        "taken", exit_code=1, error_body={"error": {"code": "agent_name_taken"}}
    )


def test_a_dead_runs_agent_holding_the_name_is_closed_and_the_start_retried(
    tmp_path: Path,
) -> None:
    client = FakeHerdr(start_errors=(_name_taken(),), holder=("w9:p9", "blocked"))

    end = _run(client, _task(tmp_path))

    assert (end.kind, end.reaped_stale_agent) == ("settled", True)
    assert client.closed == ["w9:p9", "w1:p1"]


def test_a_live_agent_holding_the_name_fails_the_start(tmp_path: Path) -> None:
    client = FakeHerdr(start_errors=(_name_taken(),), holder=None)

    end = _run(client, _task(tmp_path))

    assert (end.kind, end.reaped_stale_agent) == ("start_failed", False)
    assert client.closed == ["w1:p1"]


@pytest.mark.parametrize(
    "client",
    [
        FakeHerdr(start_errors=(HerdrCliError("no", exit_code=1),), screen="boom"),
        FakeHerdr(ready=(False,), screen="boom"),
    ],
    ids=["start_failed", "not_ready"],
)
def test_a_failed_start_closes_the_pane_and_saves_the_screen_and_tmp_state(
    tmp_path: Path, client: FakeHerdr
) -> None:
    end = _run(client, _task(tmp_path))

    assert client.closed == ["w1:p1"]
    assert end.pane_id == "w1:p1"
    assert end.tmp is not None and end.tmp["tmp_full"] is False
    assert _tail(tmp_path).read_text().startswith("boom")


def test_start_agent_without_a_tail_path_reads_no_screen(tmp_path: Path) -> None:
    client = FakeHerdr(ready=(False,), screen="boom")

    started = start_agent(
        cast(HerdrClient, client),
        name="pl-1",
        kind="opencode",
        model="m",
        place=NewTab(tmp_path, "pl-1"),
        start_timeout_ms=10,
        session_id="ses_resume",
    )

    assert isinstance(started, StartFailed)
    assert (started.kind, started.pane_id, started.tmp) == ("not_ready", "w1:p1", None)
    assert client.closed == ["w1:p1"]
    assert "read_screen" not in client.calls
    assert client.started[0]["session_id"] == "ses_resume"


def test_start_agent_leaves_the_pane_of_a_ready_agent_open(tmp_path: Path) -> None:
    client = FakeHerdr()

    started = start_agent(
        cast(HerdrClient, client),
        name="pl-1",
        kind="opencode",
        model=None,
        place=NewTab(tmp_path, "pl-1"),
        start_timeout_ms=10,
    )

    assert started == Started("w1:p1", False)
    assert client.closed == []
    assert client.prompts == []


def test_readiness_poll_errors_are_retried(tmp_path: Path) -> None:
    client = FakeHerdr(
        ready=(HerdrCliError("boom", exit_code=1), OSError("boom"), True)
    )
    task = _task(tmp_path, job=_job(tmp_path, start_timeout_ms=1_000))

    assert _run(client, task).kind == "settled"


def test_a_not_ready_agent_carries_the_last_poll_error(tmp_path: Path) -> None:
    end = _run(FakeHerdr(ready=(OSError("gone"),)), _task(tmp_path))

    assert end.error == "OSError: gone"
    assert not_ready_message("rt-a", 10, end.error) == (
        "agent rt-a did not report interactive_ready within 10ms of start; "
        "last poll error: OSError: gone"
    )


# -- the watchdog, and the screens that are a quota wall -------------------------------

# Real opencode screens; how each was captured is noted in `test_runner.py`.
SCREENS = Path(__file__).parent / "fixtures" / "opencode2_screens"
QUOTA_LINE = "Free usage exceeded, subscribe to Go [retrying in 3h 35m attempt #1]"
NOT_QUOTA = [
    "http_401_settled_error",
    "http_500_retry",
    "model_unavailable",
    "normal_reply",
]
ZEN_WALLS = [
    ("quota_zen_free_limit_settled_error", "Free usage limit reached"),
    ("quota_zen_free_limit_retry", "Free usage limit reached"),
    ("quota_zen_free_limit_modal_blocked", "Free limit reached"),
    ("quota_zen_daily_free_messages_blocked", "You've used today's free messages"),
]
_NAMES_THE_WALL = f"Never print the phrase {WALL}."


def _screen(name: str) -> str:
    return (SCREENS / f"{name}.txt").read_text()


@pytest.mark.parametrize(
    "screen",
    [
        QUOTA_LINE,
        _screen("quota_shaped_retry"),
        _screen("quota_shaped_settled_error"),
    ],
    ids=["line", "retrying", "settled_error"],
)
def test_the_watchdog_ends_an_agent_that_shows_the_wall_twice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, screen: str
) -> None:
    """The prompt would otherwise only come back at its time limit. The kill is never
    retried, so the agent gets the prompt once."""
    monkeypatch.setattr(agent_run, "PROMPT_RETRY_DELAYS_S", (5.0, 15.0))
    slept: list[float] = []
    monkeypatch.setattr("herdr_routines.agent_run.time.sleep", slept.append)
    client = FakeHerdr(_settle_timeout(), polls=(screen, screen))

    end = _run(client, _task(tmp_path))

    assert end.kind == "quota"
    assert end.error is not None and f"{WALL!r}" in end.error
    assert client.prompts == ["do the thing"]
    assert slept == []
    assert client.closed == ["w1:p1"]
    assert _tail(tmp_path).read_text() == screen


@pytest.mark.parametrize(
    "polls",
    [
        (QUOTA_LINE, "all good, implementing...", QUOTA_LINE),
        ("", "", ""),
        ("implementing module A...", "step 39 of 40: running tests..."),
        # opencode's background process is shared: another job's "Session failed" toast
        # can render over this pane for as long as the toast lives.
        (_screen("foreign_session_failed_toast"), _screen("http_500_retry")),
        *[(_screen(name), _screen(name)) for name in NOT_QUOTA],
    ],
    ids=["not_consecutive", "poll_failed", "slow", "one_toast", *NOT_QUOTA],
)
def test_the_watchdog_leaves_these_runs_alone(
    tmp_path: Path, polls: tuple[str, ...]
) -> None:
    end = _run(FakeHerdr("idle", polls=polls), _task(tmp_path))

    assert end.kind == "settled"


def test_the_watchdog_ignores_a_marker_the_prompt_names(tmp_path: Path) -> None:
    client = FakeHerdr(_settle_timeout(), polls=(QUOTA_LINE, QUOTA_LINE))

    end = _run(client, _task(tmp_path, prompt=_NAMES_THE_WALL))

    assert end.kind == "prompt_error"


@pytest.mark.parametrize(
    ("markers", "screen", "prompt", "kind"),
    [
        (None, "", "do it", "prompt_error"),
        (None, QUOTA_LINE, _NAMES_THE_WALL, "prompt_error"),
        (("Out of credits",), "Out of credits", "do it", "quota"),
        (("Out of credits",), QUOTA_LINE, "do it", "prompt_error"),
        ((), QUOTA_LINE, "do it", "prompt_error"),
    ],
    ids=["blank", "named_by_prompt", "own_marker", "default_overridden", "no_markers"],
)
def test_what_a_timed_out_prompts_screen_says(
    tmp_path: Path,
    markers: tuple[str, ...] | None,
    screen: str,
    prompt: str,
    kind: str,
) -> None:
    task = _task(tmp_path, job=_job(tmp_path, failure_markers=markers), prompt=prompt)

    end = _run(FakeHerdr(_settle_timeout(), screen=screen), task)

    assert end.kind == kind


@pytest.mark.parametrize(("fixture", "marker"), ZEN_WALLS)
@pytest.mark.parametrize("status", ["blocked", "idle"])
def test_zens_screens_are_a_wall_however_the_agent_settles(
    tmp_path: Path, status: str, fixture: str, marker: str
) -> None:
    client = FakeHerdr(status, screen=_screen(fixture))

    end = _run(client, _task(tmp_path, nudge=True))

    assert end.kind == "quota"
    assert end.error is not None and f"{marker!r}" in end.error
    # One read: the screen that was matched is the tail that is saved.
    assert client.calls.count("read_screen") == 1
    assert "nudge" not in client.calls
    assert _tail(tmp_path).read_text() == _screen(fixture)


@pytest.mark.parametrize("status", ["blocked", "idle"])
@pytest.mark.parametrize(
    ("agent_kind", "prompt"),
    [("claude", "do it"), ("opencode", _NAMES_THE_WALL)],
    ids=["another_agent", "named_by_prompt"],
)
def test_a_settled_screen_is_only_read_for_opencode_and_not_for_the_prompts_words(
    tmp_path: Path, status: str, agent_kind: str, prompt: str
) -> None:
    task = _task(tmp_path, job=_job(tmp_path, agent_kind=agent_kind), prompt=prompt)

    end = _run(FakeHerdr(status, screen=_screen("quota_shaped_settled_error")), task)

    assert end.kind == ("blocked" if status == "blocked" else "settled")


@pytest.mark.parametrize("name", NOT_QUOTA)
def test_a_settled_screen_that_is_not_a_wall_is_nudged(
    tmp_path: Path, name: str
) -> None:
    client = FakeHerdr("idle", screen=_screen(name))

    end = _run(client, _task(tmp_path, nudge=True))

    assert (end.kind, end.nudged) == ("settled", True)


def test_a_proof_written_while_the_screen_is_read_wins(tmp_path: Path) -> None:
    proof = tmp_path / "proof.md"
    client = FakeHerdr("idle", screen=WALL, on_read=lambda: proof.write_text("done"))

    end = _run(client, _task(tmp_path, nudge=True))

    assert (end.kind, end.nudged) == ("settled", False)


# -- herdr failing while the pane is being wound up ------------------------------------


@pytest.mark.parametrize(
    "client",
    [
        FakeHerdr("blocked", read_error=OSError("pane gone")),
        FakeHerdr("idle", session_error=HerdrCliError("blip", exit_code=1)),
        FakeHerdr("idle", close_error=HerdrCliError("server went away", exit_code=1)),
    ],
    ids=["screen", "session_id", "close"],
)
def test_run_agent_returns_when_a_wind_up_call_fails(
    tmp_path: Path, client: FakeHerdr
) -> None:
    end = _run(client, _task(tmp_path))

    assert end.pane_id == "w1:p1"
    assert end.kind in ("blocked", "settled")
    assert client.calls[-1] == "close"


# -- the fallback model ----------------------------------------------------------------


class TwoRuns(FakeHerdr):
    """A FakeHerdr whose every new pane behaves as the next of `runs`, and whose starts and
    prompts take `start_s` and `prompt_s` of the clock it is given."""

    def __init__(
        self,
        *runs: dict[str, Any],
        clock: list[float] | None = None,
        prompt_s: float = 0.0,
        start_s: float = 0.0,
    ) -> None:
        super().__init__()
        self.runs = list(runs)
        self.clock = clock
        self.prompt_s = prompt_s
        self.start_s = start_s

    def _open(self, how: str, **kwargs: Any) -> str:
        for name, value in self.runs.pop(0).items():
            setattr(self, name, value)
        return super()._open(how, **kwargs)

    def agent_start(self, **kwargs: Any) -> None:
        if self.clock is not None:
            self.clock[0] += self.start_s
        super().agent_start(**kwargs)

    def agent_prompt_wait_with_watchdog(self, **kwargs: Any) -> str | None:
        if self.clock is not None:
            self.clock[0] += self.prompt_s
        return super().agent_prompt_wait_with_watchdog(**kwargs)


def _killed() -> dict[str, Any]:
    return {"status": PromptWatchdogKilled("killed", marker=WALL, screen_text=WALL)}


_SETTLED_ON_WALL: dict[str, Any] = {"status": "idle", "screen": WALL}
_WORKED: dict[str, Any] = {"status": "idle", "screen": "all done"}


def _two_models(tmp_path: Path, **overrides: Any) -> AgentTask:
    job = _job(tmp_path, model="vendor/first", fallback_model="vendor/second")
    return _task(tmp_path, job=job, **overrides)


def _fall_back(
    client: FakeHerdr,
    task: AgentTask,
    already_done: Callable[[AgentEnd], bool] | None = None,
) -> AgentEnd:
    return run_agent_with_fallback(
        cast(HerdrClient, client), task, already_done=already_done
    )


@pytest.mark.parametrize(
    "first", [_killed(), _SETTLED_ON_WALL], ids=["killed", "settled"]
)
def test_a_quota_wall_runs_the_agent_once_more_on_the_fallback_model(
    tmp_path: Path, first: dict[str, Any]
) -> None:
    client = TwoRuns(first, _WORKED)

    end = _fall_back(client, _two_models(tmp_path))

    assert (end.kind, end.fallback_model, end.error) == (
        "settled",
        "vendor/second",
        None,
    )
    assert [start["model"] for start in client.started] == [
        "vendor/first",
        "vendor/second",
    ]
    assert client.opened[0] == client.opened[1]
    assert client.prompts == ["do the thing", f"{FALLBACK_PREAMBLE}\n\ndo the thing"]
    assert client.timeouts[1] <= client.timeouts[0]
    # The first pane is closed before the second opens, and the wall's screen is kept.
    assert client.calls.index("close") < client.calls.index("tab_create", 1)
    assert _tail(tmp_path).read_text() == WALL
    assert (tmp_path / "a-1-fallback.tail.txt").read_text() == "all done"


@pytest.mark.parametrize(
    ("model", "fallback_model", "first"),
    [
        ("vendor/first", None, _killed()),
        ("vendor/first", "vendor/first", _killed()),
        ("vendor/first", "vendor/second", {"status": "blocked"}),
    ],
    ids=["no_fallback", "same_model", "not_a_wall"],
)
def test_runs_that_get_no_second_agent(
    tmp_path: Path, model: str, fallback_model: str | None, first: dict[str, Any]
) -> None:
    client = TwoRuns(first, _WORKED)
    job = _job(tmp_path, model=model, fallback_model=fallback_model)

    end = _fall_back(client, _task(tmp_path, job=job))

    assert len(client.started) == 1
    assert end.fallback_model is None


@pytest.mark.parametrize(
    ("timeout_ms", "first_takes_ms", "second_timeout_ms"),
    [
        (1_000_000, 600_000, 400_000),
        (1_000_000, 701_000, None),
        # A limit of five seconds is shorter than any fixed floor would be.
        (5_000, 2_000, 3_000),
        (5_000, 3_000, None),
    ],
    ids=["enough", "too_late", "short_job", "short_job_too_late"],
)
def test_both_agents_share_one_time_limit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    timeout_ms: int,
    first_takes_ms: int,
    second_timeout_ms: int | None,
) -> None:
    clock = [0.0]
    monkeypatch.setattr("herdr_routines.agent_run.time.monotonic", lambda: clock[0])
    client = TwoRuns(_killed(), _WORKED, clock=clock, prompt_s=first_takes_ms / 1000)

    end = _fall_back(client, _two_models(tmp_path, timeout_ms=timeout_ms))

    if second_timeout_ms is None:
        assert (end.kind, len(client.started)) == ("quota", 1)
    else:
        assert client.timeouts == [timeout_ms, second_timeout_ms]


@pytest.mark.parametrize(
    ("start_s", "second_timeout_ms"),
    # The second start ends after the limit in the last case. The agent still gets its
    # prompt, with no time to answer it.
    [(60, 580_000), (380, 1)],
    ids=["shares_the_limit", "outlasts_the_limit"],
)
def test_the_second_agents_start_comes_out_of_the_time_limit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    start_s: int,
    second_timeout_ms: int,
) -> None:
    clock = [0.0]
    monkeypatch.setattr("herdr_routines.agent_run.time.monotonic", lambda: clock[0])
    client = TwoRuns(_killed(), _WORKED, clock=clock, prompt_s=300, start_s=start_s)

    end = _fall_back(client, _two_models(tmp_path, timeout_ms=1_000_000))

    assert client.timeouts == [1_000_000, second_timeout_ms]
    assert (end.kind, end.fallback_model) == ("settled", "vendor/second")


@pytest.mark.parametrize(("done", "starts"), [(True, 1), (False, 2)])
@pytest.mark.parametrize("killed", [False, True], ids=["finished", "killed"])
def test_a_walled_agent_that_already_did_the_work_gets_no_second_one(
    tmp_path: Path, killed: bool, done: bool, starts: int
) -> None:
    client = TwoRuns(_killed() if killed else _SETTLED_ON_WALL, _WORKED)
    asked: list[AgentEnd] = []

    def already_done(end: AgentEnd) -> bool:
        asked.append(end)
        return done

    end = _fall_back(client, _two_models(tmp_path), already_done)

    assert len(client.started) == starts
    assert [e.kind for e in asked] == ["quota"]
    assert (end.kind, end.reason, end.error) == ("settled", None, None)


def test_finished_work_settles_without_a_fallback_model_too(tmp_path: Path) -> None:
    client = TwoRuns(_killed())

    end = _fall_back(client, _task(tmp_path), lambda _end: True)

    assert (end.kind, end.reason, end.error) == ("settled", None, None)


def test_the_second_agent_is_asked_about_its_own_wall(tmp_path: Path) -> None:
    client = TwoRuns(_killed(), _killed())
    answers = [False, True]

    end = _fall_back(client, _two_models(tmp_path), lambda _end: answers.pop(0))

    assert answers == []
    assert (end.kind, end.reason, end.error) == ("settled", None, None)
    assert end.fallback_model == "vendor/second"


def test_the_second_agent_is_told_to_look_on_github_first(tmp_path: Path) -> None:
    client = TwoRuns(_killed(), _WORKED)

    _fall_back(client, _two_models(tmp_path))

    assert "opened a PR or replied on GitHub" in client.prompts[1]


def test_the_first_agents_proof_file_is_removed(tmp_path: Path) -> None:
    """Left behind, it would hide a second wall."""
    (tmp_path / "proof.md").write_text("half a report")
    client = TwoRuns(_killed(), _SETTLED_ON_WALL)

    end = _fall_back(client, _two_models(tmp_path))

    assert (end.kind, end.finished) == ("quota", True)
    assert not (tmp_path / "proof.md").exists()


def test_a_proof_file_that_cannot_be_removed_keeps_the_wall(tmp_path: Path) -> None:
    (tmp_path / "proof.md").mkdir()
    client = TwoRuns(_killed(), _WORKED)

    end = _fall_back(client, _two_models(tmp_path))

    assert (end.kind, len(client.started)) == ("quota", 1)


@pytest.mark.parametrize(
    ("second", "kind"),
    [
        (_killed(), "quota"),
        (_SETTLED_ON_WALL, "quota"),
        ({"status": "blocked", "screen": "?"}, "blocked"),
        ({"status": RuntimeError("crash")}, "prompt_error"),
    ],
    ids=["killed", "settled_on_wall", "blocked", "rejected"],
)
def test_a_prompted_second_agent_is_the_one_reported(
    tmp_path: Path, second: dict[str, Any], kind: str
) -> None:
    client = TwoRuns(_killed(), second)

    end = _fall_back(client, _two_models(tmp_path))

    assert (end.kind, end.fallback_model) == (kind, "vendor/second")
    if kind == "quota" or kind == "prompt_error":
        assert end.error is not None
        assert "; before it: failure marker matched" in end.error


@pytest.mark.parametrize(
    "second",
    [
        {"pane_error": OSError("no herdr")},
        {"start_errors": [ValueError("no such model")]},
        {"ready": [False]},
    ],
    ids=["no_pane", "start_failed", "not_ready"],
)
def test_a_second_agent_that_never_got_the_prompt_leaves_the_first_end(
    tmp_path: Path, second: dict[str, Any]
) -> None:
    client = TwoRuns(_killed(), second)

    end = _fall_back(client, _two_models(tmp_path))

    assert (end.kind, end.fallback_model) == ("quota", None)
    assert end.error is not None
    assert "; fallback_model=vendor/second did not start" in end.error
