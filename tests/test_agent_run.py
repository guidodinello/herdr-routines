"""`agent_run`'s interface (issue 109): one agent in one pane, from start to close.

The fake records every herdr call in order, so a test can say what was done to the pane as
well as what `run_agent` reported.
"""

from dataclasses import replace
from pathlib import Path
from typing import Any, cast

import pytest

from herdr_routines import agent_run
from herdr_routines.agent_run import (
    AgentEnd,
    AgentTask,
    KeepPane,
    NewTab,
    NewWorktree,
    Started,
    StartFailed,
    not_ready_message,
    run_agent,
    start_agent,
)
from herdr_routines.config import Job
from herdr_routines.herdr import HerdrClient, HerdrCliError, PromptWatchdogKilled

WALL = "Free usage exceeded"


class FakeHerdr:
    """HerdrClient as far as `agent_run` uses it. `status` is what the prompt settles on,
    or the error it raises; `screen` is what the pane shows."""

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
    ) -> None:
        self.status = status
        self.screen = screen
        self.writes = writes
        self.ready = list(ready)
        self.start_errors = list(start_errors)
        self.holder = holder
        self.pane_error = pane_error
        self.calls: list[str] = []
        self.opened: list[tuple[str, dict[str, Any]]] = []
        self.closed: list[str] = []
        self.started: list[dict[str, Any]] = []
        self.prompts: list[str] = []
        self.timeouts: list[int] = []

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
        answer = self.ready.pop(0) if len(self.ready) > 1 else self.ready[0]
        if isinstance(answer, BaseException):
            raise answer
        return answer

    def agent_prompt_wait_with_watchdog(self, **kwargs: Any) -> str | None:
        self.calls.append("prompt")
        self.prompts.append(kwargs["text"])
        self.timeouts.append(kwargs["timeout_ms"])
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
        return self.screen

    def agent_session_id(self, target: str) -> str:
        self.calls.append("session_id")
        return "ses_1"

    def pane_close(self, pane_id: str) -> None:
        self.calls.append("close")
        self.closed.append(pane_id)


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
        HerdrCliError(
            "timed out", exit_code=1, error_body={"error": {"code": "timeout"}}
        ),
        HerdrCliError("herdr ran past its grace", exit_code=124),
    ],
    ids=["settle_timeout", "wrapper_timeout"],
)
def test_an_ambiguous_delivery_is_never_resent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: HerdrCliError
) -> None:
    monkeypatch.setattr(agent_run, "PROMPT_RETRY_DELAYS_S", (0.0, 0.0))
    client = FakeHerdr(error)

    end = _run(client, _task(tmp_path))

    assert end.kind == "prompt_error"
    assert client.prompts == ["do the thing"]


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
    "once_settled": {"blocked", "unknown", "settled", "blocked_on_wall"},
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
