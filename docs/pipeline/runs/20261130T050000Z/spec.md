# Spec v2 — 20261130T050000Z — Week-long watch for post-start `agent_prompt_stalled`

Status: v2, stage-2 review complete. Implements
[issue 099](../../../process/issues/099-opencode2-prompt-stall-week-watch.md) only.
Background: `docs/plan-v1.md` describes the project, not this feature.
v1 is in this file's git history; `## Changelog v1→v2` at the bottom records what the
review changed and why.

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

## Review findings (v2)

1. **v1 is a procedure, not a testable contract.** Its five Approach items are prose; none
   names a check. v2 keeps them and adds `## Acceptance criteria` with one exact test name per
   item, so stage 3 can write the doc guards and stage 4 can make them pass by appending the
   hand-off entry to issue 099. No Pi evidence is claimed by this worktree.
2. **The production code boundary is frozen, not re-litigated.** The readiness gate and the
   retry whitelist landed in run 20261128T050000Z; this run has no Pi-side recurrence to
   justify touching them. Criteria 6-7 point at the existing tests that pin that boundary, so
   stage 3 must not duplicate them and stage 4 must not edit those modules.
3. **The watch itself stays open.** 099 is `status: open`; the pipeline's bookkeeping flip is
   not a week of evidence. Criteria 1 and 3-5 require the new log entry to say the confirmation
   is pending, pin the check procedure/entry contract, and refuse closing evidence. The actual
   week of scheduled runs on the Pi is outside this run and is not a claimed acceptance.
4. **ROADMAP adjacency already holds.** The 092 and 099 bullets are adjacent today; v2 pins
   that as a guard (criterion 8) rather than editing the index. Criterion 9 points at the
   existing 092-log test and criterion 10 at the existing CI meta test.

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
- `tests/` — the new doc-guard tests named in `## Acceptance criteria` (items 1-5 and 8), written
  by stage 3. They assert the issue/ROADMAP contract above; they do not change production code.

Not touched in this run: `src/herdr_routines/pipeline_run.py`, `wait_loop.py`, `runner.py`,
`herdr.py`, or any existing test. Specifically no change to `is_retryable_prompt_error` or
`PROMPT_RETRY_DELAYS_S`; those are only revisitable under item 4 with real Pi-side evidence.
Stage 3 adds new tests under `tests/`; it does not edit or rename existing ones.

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

## Acceptance criteria

Every item is `[blocking]` (must ship) or `[non-blocking]` (ship with a note if it slips), carries
a `confidence:` tier, and ends with exactly one exact test name. Items 1-5 and 8 are new doc
guards written by stage 3 under `tests/` with those exact function names. Items 6-7, 9-10 already
exist under `tests/` and pin the unchanged boundary — stage 3 must **not** duplicate them; stage 4
must not break them. No item claims that a week of Pi-side evidence was collected here.

1. [blocking] confidence: medium — Issue 099's `## Log` gains a 2026-11-30 entry recording the
   offline readiness-fix hand-off, stating that week-long production confirmation is still
   pending on the Pi, and containing no closing evidence; frontmatter stays `status: open`.
   Test: test_issue_099_log_records_offline_fix_and_pending_week_watch
2. [blocking] confidence: medium — The entry pins the repeatable Pi-side check: scan
   `history.jsonl` and `herdr-routines.log*` for `agent_prompt_stalled` since the previous check,
   focus on runs whose first prompt follows an opencode start, and for each hit record timestamp,
   run/job, agent kind/model, log excerpt, and retry absorption.
   Test: test_issue_099_log_pins_the_pi_check_procedure
3. [blocking] confidence: medium — The entry defines the log contract: date, evidence source(s),
   window covered, whether any `agent_prompt_stalled` occurred on an opencode start, and whether
   a retry absorbed any — including runs that ended `done`.
   Test: test_issue_099_log_defines_the_evidence_entry_contract
4. [blocking] confidence: medium — The closing rule requires a week of scheduled runs with no
   such occurrence plus a closing entry carrying the evidence; this run neither flips 099 to
   `done` nor writes closing evidence, and the pipeline's bookkeeping flip is called out as bookkeeping.
   Test: test_issue_099_closing_rule_requires_a_clean_week
5. [blocking] confidence: medium — The recurrence rule records timestamp, run/job, agent
   kind/model, excerpt and retry absorption, then applies only the smallest evidence-matching fix
   with a regression test proving no double-prompt on ambiguous delivery; it never broadens
   retries to settle timeouts, wrapper timeouts (exit 124), exit-0 shape errors, or unknown delivery.
   Test: test_issue_099_recurrence_response_stays_narrow
6. [blocking] confidence: high — The production boundary holds: every pipeline stage's first
   prompt still waits for `interactive_ready` through the shared bounded poll. This existing test
   is a guard, not work for stage 3 to rewrite.
   Test: test_pipeline_stage_waits_for_interactive_ready_before_first_prompt
7. [blocking] confidence: high — The retry whitelist is unchanged: provably early
   `agent_prompt_stalled` stays retryable while settle/wrapper timeouts, exit-0 shape errors,
   `timeout`, a missing code and a non-dict body are not. This existing test is a guard, not work
   for stage 3 to rewrite.
   Test: test_prompt_retry_whitelist_unchanged_for_stalled_and_terminal_shapes
8. [non-blocking] confidence: medium — `ROADMAP.md` keeps the 099 bullet immediately after the
   092 bullet, both issue files remain linked, and neither entry's status is restated in prose.
   Test: test_roadmap_keeps_099_directly_after_092
9. [non-blocking] confidence: medium — Issue 092's log still records the offline fix and the
   hand-off to 099, and 099 remains `status: open` in the working tree. This existing test stays
   green unchanged.
   Test: test_issue_092_log_and_followup_watch_are_recorded
10. [non-blocking] confidence: medium — Meta: `scripts/ci-check.sh` still runs lint, strict mypy
    and the full suite, and the blocking doc/code guards are defined before the non-blocking ones.
    This existing test stays green unchanged.
    Test: test_ci_green_with_opencode_readiness_blocking_tests_run_first

`scripts/ci-check.sh` is the stage-5 gate, not a pytest test.

## Review

- blocking: 1-7 — the honest hand-off entry (1), pinned check procedure (2), evidence entry
  contract (3), clean-week closing rule (4), narrow recurrence rule (5), and the frozen
  readiness/retry boundary (6-7). Failure here would either fabricate evidence or weaken the fix.
- non-blocking: 8-10 — ROADMAP adjacency, the existing 092-log test, and the CI meta check. The
  week-long watch itself is tracked in issue 099 and cannot be completed by this code run.
- confidence: medium — 1-5 and 8-10 are doc assertions or existing meta guards; they verify the
  contract is recorded, not that the Pi-side week of evidence exists.
- confidence: high — 6-7 are deterministic existing tests over fake clients and error bodies;
  they pin the unchanged production boundary.
- confidence: low — none asserted here. Whether opencode 2 still stalls across a week of
  scheduled runs is off-worktree evidence and stays in issue 099.

## Changelog v1→v2

- Retitled the document **v2**, marked the stage-2 review complete, and kept v1's Problem,
  Approach and Risks substance intact (v1 itself remains in git history).
- Added `## Review findings (v2)`: v1 has no mechanical checks; the readiness gate and retry
  whitelist are frozen rather than re-litigated; the watch stays open with no closing evidence;
  ROADMAP adjacency already holds and is pinned instead of edited.
- Added `## Acceptance criteria` with 10 numbered items. Each carries a `[blocking]` or
  `[non-blocking]` tier plus a `confidence:` tier and ends with exactly one named-test anchor.
- Split v1's Approach 1-3 into independently failing doc guards: the honest hand-off entry (1),
  the Pi-side check procedure (2), the evidence entry contract (3), the clean-week closing rule
  (4), and the narrow recurrence response (5). ROADMAP adjacency from Approach 3 became (8).
- Pointed (6) and (7) at the existing readiness-gate and retry-whitelist tests, and (9) and (10)
  at the existing 092-hand-off and CI meta tests, so stage 3 writes only new tests and stage 4
  cannot quietly change the production boundary.
- Clarified `## Files touched`: added the stage-3 doc-guard tests and revised the not-touched
  paragraph to say no production module or existing test is edited. v1's scope boundary is unchanged.
- Added `## Review` to restate the tier and confidence split and to state explicitly that no
  week of production evidence is claimed by this run.
- No code, issue, test or ROADMAP file is changed by this v2 edit: only this spec is edited and
  committed.
