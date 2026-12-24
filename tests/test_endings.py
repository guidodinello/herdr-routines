"""The endings module's own interface (issue 113): what each call writes and sends, and
what it refuses. The flows are tested where they are."""

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

import pytest

from herdr_routines.config import Job
from herdr_routines.dispatch_common import Occurrence
from herdr_routines.endings import Notice, PrRef, Run, end_unexpected, pass_over
from herdr_routines.history import (
    HistoryExtra,
    HistoryRecord,
    append,
    read_job,
)
from herdr_routines.schedule import open_run
from tests.test_runner import make_job

NOW = datetime(2026, 1, 1, 5, 0, tzinfo=UTC)


class _Client:
    def __init__(self, *, broken: bool = False) -> None:
        self.sent: list[tuple[str, str | None, str]] = []
        self.broken = broken

    def notification_show(
        self, title: str, *, body: str | None = None, sound: str = "none"
    ) -> None:
        if self.broken:
            raise RuntimeError("no notification daemon")
        self.sent.append((title, body, sound))


def _run(
    tmp_path: Path,
    *,
    job: Job | None = None,
    client: Any = None,
    run_id: str = "a-1",
    now: datetime = NOW,
    **extra: Any,
) -> Run:
    occurrence = cast(HistoryExtra, {"trigger": "cron", **extra})
    return Run(
        job=job or make_job(tmp_path),
        history_path=tmp_path / "history.jsonl",
        client=client if client is not None else cast(Any, _Client()),
        now=now,
        occurrence=Occurrence(run_id, occurrence),
    )


def _start(run: Run) -> None:
    append(
        run.history_path,
        HistoryRecord.new(
            ts=run.now,
            job=run.job.name,
            state="running",
            run_id=run.occurrence.run_id,
            extra=HistoryExtra(trigger="cron"),
        ),
    )


def _rows(run: Run) -> list[tuple[str, str | None, dict[str, Any]]]:
    return [
        (r.state, r.run_id, dict(r.extra or {}))
        for r in read_job(run.history_path, run.job.name)
    ]


def test_an_ending_is_one_row_and_one_message(tmp_path: Path) -> None:
    client: Any = _Client()
    run = _run(tmp_path, client=client, event_id="evt-1", event_number=7)

    result = run.end("failed", "repo_sync_failed", error="dns")

    assert result == ("a: failed (repo_sync_failed)", True)
    assert _rows(run) == [
        (
            "failed",
            "a-1",
            {
                "reason": "repo_sync_failed",
                "error": "dns",
                "trigger": "cron",
                "event_id": "evt-1",
                "event_number": 7,
            },
        )
    ]
    assert client.sent == [("herdr-routines: a failed", "repo_sync_failed", "request")]


@pytest.mark.parametrize(
    ("policy", "sent"),
    [
        ("terminal", []),
        ("always", [("herdr-routines: a skipped", "no_target", "none")]),
    ],
)
def test_nothing_to_do_is_news_only_for_always(
    tmp_path: Path, policy: str, sent: list[tuple[str, str, str]]
) -> None:
    client: Any = _Client()
    run = _run(tmp_path, job=make_job(tmp_path, notify_policy=policy), client=client)

    assert run.end("skipped", "no_target") == ("a: skipped (no_target)", False)
    assert client.sent == sent


def test_a_progress_row_does_not_end_the_run(tmp_path: Path) -> None:
    run = _run(tmp_path, event_id="evt-1")
    _start(run)

    run.progress(PrRef(7), "done")

    assert open_run(read_job(run.history_path, "a")) is not None
    run.end("done", notice=Notice(kind="finding", body="one fixed"))
    assert open_run(read_job(run.history_path, "a")) is None


def test_neither_call_takes_the_others_row(tmp_path: Path) -> None:
    run = _run(tmp_path)

    with pytest.raises(ValueError, match="progress"):
        run.end("done", facts=HistoryExtra(pr_number=7))
    with pytest.raises(ValueError, match="end"):
        run.progress(PrRef(7), "done", facts=HistoryExtra(trigger="cron"))

    assert _rows(run) == []


def test_a_message_that_cannot_be_sent_leaves_the_row(tmp_path: Path) -> None:
    run = _run(tmp_path, client=_Client(broken=True))

    assert run.end("failed", "launch_failed") == ("a: failed (launch_failed)", True)
    assert [state for state, _, _ in _rows(run)] == ["failed"]


def test_a_fallback_that_raises_is_closed_although_the_first_run_has_ended(
    tmp_path: Path,
) -> None:
    client: Any = _Client()
    first = _run(tmp_path, client=client)
    _start(first)
    fallback = first.fall_back(facts=HistoryExtra(agent="rt-a"))

    end_unexpected(
        first.job,
        first.history_path,
        client=client,
        now=NOW,
        error=RuntimeError("boom"),
        occurrence=first.occurrence,
        holds_job_lock=True,
    )

    assert open_run(read_job(first.history_path, "a")) is None
    assert [(state, run_id) for state, run_id, _ in _rows(first)][-1] == (
        "failed",
        fallback.occurrence.run_id,
    )
    assert client.sent == [("herdr-routines: a failed", "unexpected_error", "request")]


def test_a_raise_after_the_ending_writes_and_sends_nothing(tmp_path: Path) -> None:
    client: Any = _Client()
    run = _run(tmp_path, client=client)
    _start(run)
    run.end("done")

    end_unexpected(
        run.job,
        run.history_path,
        client=client,
        now=NOW,
        error=OSError("lock release"),
        occurrence=run.occurrence,
        holds_job_lock=False,
    )

    assert [state for state, _, _ in _rows(run)] == ["running", "done"]
    assert client.sent == [("herdr-routines: a done", None, "done")]


def test_an_error_outside_any_run_is_told_once_a_day_until_a_run_finishes(
    tmp_path: Path,
) -> None:
    client: Any = _Client()
    job = make_job(tmp_path)

    def decision_raises(at: datetime) -> int:
        end_unexpected(
            job,
            tmp_path / "history.jsonl",
            client=client,
            now=at,
            error=RuntimeError("boom"),
            occurrence=None,
            holds_job_lock=False,
        )
        return len(client.sent)

    assert decision_raises(NOW) == 1
    assert decision_raises(NOW + timedelta(minutes=5)) == 1
    assert decision_raises(NOW + timedelta(hours=24)) == 2
    assert decision_raises(NOW + timedelta(hours=25)) == 2

    later = _run(tmp_path, client=client, run_id="a-2", now=NOW + timedelta(hours=26))
    pass_over(
        job,
        later.history_path,
        client=later.client,
        now=later.now,
        state="skipped",
        reason="agent_name_live",
    )
    assert decision_raises(NOW + timedelta(hours=27)) == 2

    later.end("done")
    sent = len(client.sent)
    assert decision_raises(NOW + timedelta(hours=28)) == sent + 1


def test_an_error_is_told_even_when_history_cannot_be_written(tmp_path: Path) -> None:
    client: Any = _Client()
    unwritable = tmp_path / "history.jsonl"
    unwritable.mkdir()

    summary = end_unexpected(
        make_job(tmp_path),
        unwritable,
        client=client,
        now=NOW,
        error=RuntimeError("boom"),
        occurrence=None,
        holds_job_lock=False,
    )

    assert summary == "a: failed (unexpected_error)"
    assert [body for _, body, _ in client.sent] == ["unexpected_error"]
