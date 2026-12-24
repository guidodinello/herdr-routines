"""`herdr-routines ps`: what's currently running across Herdr and the pipeline.

Read-only merge of two sources (spec 20260825T070012Z):
- live agents via `HerdrClient.agent_statuses()` (same CommandRunner seam as tick),
- in-progress pipeline runs, found by the watchdog's own finder
  (`pipeline_watchdog.find_inflight_runs`: a `state.json` in the run's worktree and no
  terminal report yet).

A matching run enriches a bare agent name like `pl-4-20260825T070012Z` to "pipeline run
20260825T… stage 4/7". The stage comes from the agent's name, so during a stage 5 CI fix
round (the implementer's `pl-4-…` agent) it reads 4.
Every failure here is fail-open: an unreachable Herdr server or an unreadable
state.json degrades to a warning, never a crash.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from herdr_routines.herdr import LIVE_AGENT_STATUSES, HerdrClient, HerdrCliError
from herdr_routines.history import default_history_path
from herdr_routines.pipeline_stages import STAGES
from herdr_routines.pipeline_watchdog import (
    _stage_from_agent_name,
    default_worktrees_root,
    find_inflight_runs,
    recorded_pipeline_deadlines,
)
from herdr_routines.runner import default_reports_dir
from herdr_routines.table import render_table

# The pipeline workflow (docs/pipeline/design.md) runs every stage in `STAGES`, numbered
# 1..N; worker agents are named pl-<stage>-<run_id>. Derived, so adding a stage cannot
# leave `ps` rendering "stage 7/6".
TOTAL_PIPELINE_STAGES = len(STAGES)


@dataclass(frozen=True, slots=True)
class PsRow:
    agent: str
    status: str
    detail: str


def _pipeline_detail(agent: str, run_ids: Sequence[str]) -> str:
    """The stage the agent's own name carries: `state.json`'s `current_stage` is the last
    stage that passed its gate, not the one running."""
    for run_id in run_ids:
        stage = _stage_from_agent_name(agent, run_id)
        if stage is not None:
            return f"pipeline run {run_id[:10]}… stage {stage}/{TOTAL_PIPELINE_STAGES}"
    return ""


def build_ps_rows(
    agent_statuses: Mapping[str, str], run_ids: Sequence[str]
) -> list[PsRow]:
    """One row per live (working) agent, bare names enriched to their pipeline run's
    stage indicator when an in-progress run matches the name (`pl-<N>-<run_id>`).
    Settled idle/done agents stay registered until their pane closes but are not
    "currently running" (LIVE_AGENT_STATUSES), so they are not listed."""
    return [
        PsRow(agent=name, status=status, detail=_pipeline_detail(name, run_ids))
        for name, status in sorted(agent_statuses.items())
        if status in LIVE_AGENT_STATUSES
    ]


def collect_ps_rows(client: HerdrClient) -> tuple[list[PsRow], list[str]]:
    """Query Herdr and the pipeline worktrees; returns (rows, warnings). Never raises on
    HerdrCliError/OSError — an unreachable server yields an empty table plus warning so
    `ps` stays usable on hosts where Herdr is down."""
    try:
        agent_statuses = client.agent_statuses()
    except (HerdrCliError, OSError) as e:
        return [], [f"herdr unavailable, showing nothing running: {e}"]
    runs = find_inflight_runs(
        default_worktrees_root(),
        default_reports_dir(),
        recorded_pipeline_deadlines(default_history_path()),
    )
    return build_ps_rows(agent_statuses, [run.run_id for run in runs]), []


def render_ps(rows: list[PsRow]) -> str:
    """DETAIL is dropped when no row has one. Only pipeline agents (`pl-<N>-<run_id>`) can
    be enriched; routine agents (`rt-<job>`) have no detail to show, because
    `HerdrClient.agent_statuses()` reads only name/agent_status out of `herdr agent list`.
    On a host running routines but no pipeline that left an always-empty column. `--json`
    keeps the field unconditionally, so scripting sees a stable shape."""
    if any(r.detail for r in rows):
        return render_table(
            ["AGENT", "STATUS", "DETAIL"],
            [[r.agent, r.status, r.detail] for r in rows],
        )
    return render_table(["AGENT", "STATUS"], [[r.agent, r.status] for r in rows])
