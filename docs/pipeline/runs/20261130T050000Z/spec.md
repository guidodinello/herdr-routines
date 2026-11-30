# Spec v1 — 20261130T050000Z — Week-long watch for post-start `agent_prompt_stalled`

Status: v1, stage-1 draft. Implements
[issue 099](../../../process/issues/099-opencode2-prompt-stall-week-watch.md) only.
Background: `docs/plan-v1.md` describes the project, not this feature.

## Problem

Issue 092's race is known and its offline-provable half is fixed: a prompt sent right after
`herdr agent start` reported idle could return `agent_prompt_stalled` while opencode 2 printed
"Starting background server…". The 20261128T050000Z run gated every pipeline stage's first
prompt on `runner._wait_for_agent_ready` in `pipeline_run._start_and_prompt`, bounded by
`start_timeout_ms`, and deliberately left the retry whitelist unchanged.

Removing the known cause is not the same as confirming the fix. Absence of a terminal failure is
weak evidence because a prompt retry can absorb a stall and the run still end `done`; the error
has to be looked for in the logs, not inferred from clean history. That evidence lives in
`history.jsonl` and `herdr-routines.log*` on the Pi, over a week of scheduled runs.

This code run cannot supply it. The files are off-worktree, and pipeline bookkeeping flips the
picked issue to `status: done` before the PR opens (the reason 092's time-gated half was parked
in 099 in the first place). So 099 is an operational watch with a conditional narrow fix, not an
offline code feature: this run's job is to pin the check procedure, the evidence log contract,
and the response rule, without claiming a week of evidence it did not collect.

## Approach

1. **Do not claim the watch.** Keep 099's log honest: the offline readiness fix is in, the
   week-long production confirmation is still pending on the Pi. Do not fabricate checks or write
   closing evidence; the pipeline's `status: done` flip is bookkeeping, not proof, and the log
   must say so.
2. **Pin the repeatable Pi-side check (operator, not this worktree).** Scan `history.jsonl` and
   `herdr-routines.log*` for `agent_prompt_stalled` since the previous check, focusing on runs
   whose first prompt follows an opencode start. For each hit record timestamp, run/job, agent
   kind/model, the log excerpt, and whether prompt retry absorbed it — a run that succeeded can
   still hide a stall, so terminal state alone is not evidence.
3. **Define the log entry.** One entry per check in 099's `## Log` carrying date, evidence
   source(s), window covered, whether any `agent_prompt_stalled` occurred on an opencode start,
   and whether a retry absorbed any of them. After a week of scheduled runs with no such
   occurrence, add a closing entry with the evidence and flip the issue to `done`. Keep the
   ROADMAP entry for 092 directly next to 099's — never drop either.
4. **If a stall recurs, fix narrowly.** Apply only the smallest evidence-matching change: either
   strengthen the readiness gate if the current `interactive_ready` probe proved insufficient
   (still bounded, still failing with a named reason), or extend retry classification only for a
   provably early, unambiguous `agent_prompt_stalled`. Add a regression test that proves no
   double-prompt on ambiguous delivery. Do not broaden retries to settle timeouts, wrapper
   timeouts (exit 124), exit-0 shape errors, or unknown delivery.
5. **Scope boundary.** No production code change belongs in this run: the readiness gate already
   landed and no recurrence has been observed here. `is_retryable_prompt_error`,
   `PROMPT_RETRY_DELAYS_S`, `runner.py`, `herdr.py`, and the shared skills stay untouched unless a
   real Pi-side recurrence justifies item 4.

## Files touched

Expected for this run:

- `docs/pipeline/runs/20261130T050000Z/spec.md` — this spec.
- `docs/process/issues/099-opencode2-prompt-stall-week-watch.md` — append an entry recording the
  offline-fix hand-off, the check procedure and evidence-log contract above, and that production
  confirmation is still pending. Do not write closing evidence or claim a clean week.
- `ROADMAP.md` — verify that the 099 bullet remains immediately after the 092 bullet; no edit
  needed if both are already present, and neither entry is removed.

Not touched in this run: `src/herdr_routines/pipeline_run.py`, `wait_loop.py`, `runner.py`,
`herdr.py`, or any test. Specifically no change to `is_retryable_prompt_error` or
`PROMPT_RETRY_DELAYS_S`; those are only revisitable under item 4 with real Pi-side evidence.

## Risks

- **Clean outcomes are not clean evidence.** A prompt retry can absorb `agent_prompt_stalled`
  while the run ends `done`. Counting successful runs instead of grepping the logs for the error
  would close the issue on exactly the weak signal it exists to guard against.
- **The evidence is off-worktree and the flip is premature.** A code run cannot inspect the Pi's
  `history.jsonl`/logs, yet bookkeeping marks the issue done before the PR opens. Without an
  explicit "watch pending" log entry, the flip reads as a false week-long confirmation.
- **Over-broad retry risks double-prompting.** If a recurrence is found, extending retry
  classification beyond provably early, unambiguous delivery risks resending a prompt that was
  actually delivered — duplicate side effects. The whitelist is a safety boundary, not a knob.
- **A longer wait can mask the root cause.** Strengthening the readiness gate may only convert a
  fast stall into a bounded timeout. Keep the bound and the named failure so the residual problem
  stays visible to the operator checks.
- **Roadmap drift.** The 092 and 099 entries must stay adjacent; flipping or archiving one must
  not silently drop the other.
