# Failure reaping & quota-exhaustion handling

Status: proposed (phase 1 approved 2026-08-23; phase 2 shipped 2026-08-26, see §8)
Related: [plan-v1.md](plan-v1.md) §4 (state machine), §6 (report contract), §7 (test tiers)

Since issue 109 the code this document places in `runner.py` lives in `agent_run.py`: one
`run_agent` runs the agent of every routine, gated and audit job, and its `keep_pane` argument says which panes stay open
(it replaces `_reap_failed_run_pane`). §1 to §6 keep the names of the time.

## 1. Problem

Two incidents (2026-08-22, 2026-08-23), same shape. An opencode/big-pickle agent hits
OpenCode's free-tier limit ("Free usage exceeded, subscribe to Go"), renders a modal, and sits
in an API-retry loop — it never settles. Consequences, in order:

1. `runner._prompt_with_retry` blocks inside `herdr agent prompt --wait` until `timeout_ms`
   elapses (90 min for fitted-implementer, 60 min for fitted-pr-review), then raises
   (`error.code == "timeout"` — deliberately non-retryable).
2. `execute_run` returns `RunOutcome(state="failed", reason="agent_prompt_failed")`
   **leaving the working agent and its pane/workspace alive** (runner.py, prompt-failed path).
3. Because ticks run sequentially under the flock (plan-v1 §3), the next job in the same tick
   starts up to one full timeout late.
4. Every subsequent tick skips the job forever: `_live_agent_exists` sees
   `agent_status == "working"` ∈ LIVE_AGENT_STATUSES → `skipped (agent_name_live)`
   (tick.py). Nothing self-heals: the start-of-run stale-pane reap only touches *settled*
   agents (SETTLED_AGENT_STATUSES), by design.

   (Issue 051 later added a narrower self-heal for the sibling wedge where a prior run
   ended `blocked`/`unknown` and its still-registered agent makes `agent start` fail
   `agent_name_taken` every run: on that specific error, `runner` force-closes the
   parked pane via `herdr.sticky_agent_pane` and retries the start once, recording
   `RunOutcome.reaped_stale_agent`. The pre-start reap above is still settled-only.)
5. No diagnostic tail is written on any failure path (the `.tail.txt` write lives after the
   settle-success check), so postmortem requires manual `herdr agent read` against a pane that
   the wedge itself encourages you to delete.

Manual recovery (2026-08-23): `herdr agent send-keys <name> esc`, then close the run's
workspaces. Worktrees were clean — the agents died before doing any work — but nothing in the
toolchain made that discoverable.

## 2. Goals / non-goals

Goals (phase 1, this spec):

- G1 — a failed run never leaves its agent or pane behind; every post-start failure path
  deterministically reaps the pane it created.
- G2 — quota exhaustion is classified as a first-class failure reason
  (`quota_exhausted`), visible in history.jsonl, notifications, and reports.
- G3 — failure paths leave diagnostic evidence (visible-screen tail) before reaping.
- G4 — zero config changes required on the Pi (`jobs.yaml` stays valid as-is).

Non-goals (deferred, see §8 and the Parking Lot):

- Mid-run fast-fail watchdog (phase 2).
- Automatic provider/model switching on quota exhaustion for phase 1 — shipped later as a
  scoped v1 in §9 (single `fallback_model`, retried once; not the full ordered failover list).
- Reaping `blocked` or `interrupted_unknown` runs (both deliberate human-follow-up states,
  plan-v1 §4; herdr.py SETTLED_AGENT_STATUSES comments).
- Same-day retry after quota failure (catch_up_minutes governs missed *schedules*, not failed
  terminal runs; a rolling-window quota makes same-day retries near-certain to re-fail).

## 3. Design

### 3.1 Reap-on-failure (G1)

New private helper in `runner.py`:

```python
def _reap_failed_run_pane(client, *, job_name, pane_id) -> None
```

Best-effort, never raises (mirrors the existing stale-reap try/except at the top of
`execute_run`): logs a warning on any exception. Calls `client.pane_close(pane_id)` — the pane
was created by this very run, so closing it is ours to do; sibling tabs/workspaces are
untouched (same reasoning as the existing single-pane stale reap).

Call sites — the reap fires on every `RunOutcome` returned *after* `agent_start` succeeded,
except the two preserved states:

| Outcome path                         | reason                                         | Reap? | Rationale                                                                                   |
| ------------------------------------ | ---------------------------------------------- | ----- | ------------------------------------------------------------------------------------------- |
| `agent_start_failed`                 | agent_start_failed                             | yes   | our pane, run dead; also stops leaking empty workspaces                                      |
| readiness poll exhausted             | agent_not_interactive                          | yes   | half-started agent in our pane                                                               |
| prompt raise (incl. settle-timeout)  | agent_prompt_failed / quota_exhausted          | yes   | the wedge case                                                                               |
| watchdog marker match (phase 2)      | quota_exhausted                                | yes   | fast-fail: delivered child killed after two consecutive visible-screen hits, tail persisted first — see §8 |
| settled `blocked`                    | blocked                                        | **no** | answerable from bed via herdr-push (ROADMAP Next)                                            |
| settled `unknown`                    | unsettled_status_unknown → interrupted_unknown | **no** | evidence preservation (plan-v1 §4 bucket)                                                    |
| settled other (defensive)            | unsettled_status_<status>                      | yes   | herdr claims it is still working → would wedge                                               |
| settled off-schema value             | unsettled_status_unrecognized                  | yes   | herdr emitted a status outside its schema; raw value is in the boundary warning log          |
| `no_report` / `done`                 | —                                              | no    | existing retention policy unchanged (ROADMAP Next: retention policy)                         |

Ordering: tail capture (§3.3) happens *before* the close, obviously; the close happens before
returning the outcome so even an immediately-following tick sees no live agent.

### 3.2 Quota classification (G2)

After the prompt-failed catch (and before reaping), read the screen once via the new
`agent_read_visible` (§3.3) and scan for failure markers:

- New module constant in `runner.py`:
  `DEFAULT_FAILURE_MARKERS = ("Free usage exceeded", "Free usage limit reached", "Free limit reached")`
  (the second is Zen's API wording, issue 096; the third is the opencode 2 TUI's free-limit
  modal title, seen on the first real Zen quota tail, issue 097)
- Effective markers: `runner.effective_failure_markers(job.failure_markers)` (config, §3.4) —
  `None` uses the default tuple, an explicit `()` opts out of scanning on every dispatch path.
- On match: `reason="quota_exhausted"`, `error=f"failure marker matched: {marker!r}"`.
  Otherwise reason stays `agent_prompt_failed` with the existing error string.

False-positive guard (important — the visible screen contains the *echo* of our own prompt,
which is how the modal was observed interleaved with prompt text on 08-23): a marker that
appears verbatim in the job's substituted prompt is skipped for that scan
(`if marker in prompt_text: continue`). Documented in the schema notes: don't author prompts
containing marker phrases.

opencode 2's captured corpus (issue 091, fixtures under
`tests/fixtures/opencode2_screens/`) confirms both shapes use the same verbatim marker:

| Shape | Fixture | Detection path |
| ----- | ------- | -------------- |
| retry line while the prompt is in flight (`working`, `⚠ Retrying in 5s · attempt 5 · Free usage exceeded, subscribe to Go`) | `quota_shaped_retry.txt` | the in-flight `wait_loop.prompt_with_watchdog` watchdog scan — same marker on two consecutive polls |
| terminal line after the wait returns (`idle`, `Error: Free usage exceeded, subscribe to Go`) | `quota_shaped_settled_error.txt` | `wait_loop.settled_screen_marker` called by `agent_run.run_agent`, so by every job kind that runs its agent through it: one read (a settled screen is static, so a second read adds nothing), only for opencode agents, only on the settled-success + missing/empty-report path |
| Zen retry line (`⚠ Retrying in 5s · attempt 5 · Free usage limit reached. …`) | `quota_zen_free_limit_retry.txt` | the same in-flight watchdog scan, with Zen's real wording |
| Zen terminal line (`Error: Free usage limit reached. …`) | `quota_zen_free_limit_settled_error.txt` | the same one-read settle scan, with Zen's real wording |
| real Zen free-limit modal over the prompt, herdr settles `blocked` (`Free limit reached` / `You've used today's free messages. Resets at …`) | `quota_zen_free_limit_modal_blocked.txt` (verbatim tail of `fitted-pr-review-5-20261127T130000Z` on the Pi) | the blocked-settle branch below; the API text never appears on this screen, only the modal title does |
| either Zen line when herdr settles `blocked` | both Zen fixtures | the blocked branch of `agent_run.run_agent` scans the tail it already captured (one read, opencode only, prompt guard): a match returns `quota_exhausted`, and `run_agent` captures the session id and closes the runner-owned pane; root-mode panes stay open, and a non-quota screen stays `failed / blocked` with its pane open (the gated flows close their worker's pane either way) |

Both Zen fixtures carry the real wording in the stub's layout, not a captured screen. Matching
is a plain substring test over the whole visible screen, so chrome and indentation are
irrelevant; a wrap *inside* the marker is the one layout that could break it. The marker ends
at column 36 in the settled fixture and column 60 in the retry fixture, so a pane at least
that wide cannot split it; rewrapping either message at 80 and 120 columns leaves the marker
intact. This bound is derived from fabricated fixtures. The first real tail (issue 097) showed
neither line: the TUI drew a modal titled `Free limit reached`, centred over the prompt in a
117-column pane, ending at column 48 on its own line. That 18-character title is the marker
for the real screen.

`foreign_session_failed_toast.txt` has the marker too. The in-flight watchdog requires the
same marker on two consecutive polls, so a foreign session's toast cannot reap a healthy
run. The settle scan reads once, so a toast on a settled no-report run is classified quota
(a run that already failed, so only its reason and the skipped nudge change); a run that
wrote a report is never scanned. `normal_reply.txt`, `model_unavailable.txt`, `http_401_settled_error.txt`
and `http_500_retry.txt` contain no marker and are never reaped as quota exhaustion — a bad
key, a 5xx or a missing model must keep their own failure reasons.

Classification's screen reads are confined to runs that are already failing: the
`agent_prompt_failed` catch above, the blocked settle, and the settled-success +
missing/empty-report (`no_report`) path. On the latter, the settle scan replaces the one-shot
nudge when it confirms a marker,
persists its last read as `{run_id}.tail.txt`, and re-stats the report after its two reads so a
report written during the scan still wins. Healthy runs — a settled run with a written,
non-empty report — are never scanned: no polling and no extra reads on the success path, so a
settle scan can never downgrade a `done` run.

The PR and event fix workers need no report, so there the scan also reads workers that
succeeded. A marker found on a finished worker's screen only explains a failure: the settle
gates still run, and if all of them pass (`pushed_or_replied` or `commented_or_linked` reads
GitHub) the run is `done`. Otherwise it is `quota_exhausted`, with the marker as `error`. The
base flow has no settle gates, so there the marker wins.

After a wall a gated job starts no worker for `dispatch_common.QUOTA_WAIT` (55 minutes). A
scheduled run that falls inside it is skipped with `quota_wait` and stays owed, as a
`checkout_busy` one does. A run a person asked for ignores the wait and always notifies.

A match is only text on a screen, so it can be false: a worker reviewing a change to these
markers shows them. In the gated flows a wall costs no attempt (issue 105), so three bounds
hold a false one:

- A target that hit a wall goes to the back of the queue (`auto_fix.quota_queue`): PR
  and event flows, and multi-target routines, where the order applies before
  `max_targets_per_run`. The others get their turn on a later run. A target whose last launch
  started no agent (below) goes back too, and the oldest trouble, a wall or such a launch, is
  tried first. Either is forgotten after `auto_fix.QUOTA_WALL_MEMORY` (24 hours), but not before
  a target has had a turn since: for a wall, one without a wall; for a failed launch, one that was
  no failed launch either.
- A target that keeps hitting the wall is tried once a day (issue 117), in the same flows. It
  waits `auto_fix.QUOTA_DAILY_WAIT` (24 hours less one tick) after its last wall when it has
  `auto_fix.QUOTA_WALLS_IN_A_ROW` (8) or more in a row **and** they span more than
  `auto_fix.QUOTA_USAGE_WINDOW` (5 hours), so one usage window never puts a target off by a
  day. Only a worker that ends on that target without a wall (`done`, or `failed` for another
  reason) starts the count again; it is never forgotten by age. A launch that started no agent
  (below) does not. A waiting target takes no slot and gets no history row. A run a person
  asked for tries it anyway.
- A gated job (PR, event and base) tells the first wall of a streak, then once every
  `auto_fix.QUOTA_WALL_MEMORY` (24 hours) less one tick, so that a timer that fires a few
  seconds early does not skip a day, naming the target and the marker that matched
  (`endings`). A nightly job that starts more than five minutes earlier than the night before
  is told the night after. Walls in one finished run after another are a streak; skips, waits
  and event polls do not break it. A run that cannot reach its repository or GitHub (`clone_failed`,
  `repo_sync_failed`, `repo_detection_failed`, `pr_list_failed`, `gh_auth_missing`) is told by
  the same rule, and so is what keeps raising. Multi-target routines and audits tell every failed
  run.

**A launch that starts no agent** (issue 121) uses up no fix attempt of its PR or event. The
criterion is what herdr said: `herdr agent start` returns once it detected the agent's process, so
a launch is free when that call failed or was never made (`clone_failed`, `repo_sync_failed`,
`report_dir_creation_failed`, `worktree_creation_failed`, `head_ref_check_failed`,
`pane_creation_failed`, `agent_start_failed`). From the moment herdr reported the agent it costs an
attempt, `agent_not_interactive` included, and so does a row that cannot tell. `Rule.spends` in
`reasons.py` says it for each reason. Failed launches have a limit of their own
(`auto_fix.launch_queue`):

- After one, that target waits `auto_fix.LAUNCH_WAIT` (55 minutes) and goes to the back of the
  queue. The wait turns the count into time, whatever the cadence.
- After `auto_fix.LAUNCH_LIMIT` (24) in a row, which takes at least 21 hours, the tick no longer
  launches it: one `launch_limit_reached` row and one message. A night without a working binary
  stays well under that.
- A row that says an agent started on the target, or may have, begins the count again: its result
  or, where the flow writes one for each target, its `running` row. The PR flow writes none (issue
  128), so a PR's worker that is killed with the tick clears nothing. A gap of more than
  `auto_fix.LAUNCH_MEMORY` (8 days) between two failed launches before the limit begins it again too.
- A run a person asked for ignores the wait and the stop, and has the stopped targets first. It is
  the way back: once an agent starts, the tick launches the target again too.
- A run in which a launch failed and no agent started ends as `launch_failed`, told once and then
  once a day. A run in between whose targets only wait does not end that quiet time.

A fault of more than about a day stops every open PR or event it touches, with one message each.
A person's run then brings back at most `max_workers_per_tick` of them, so it may have to be
repeated.

### 3.3 Visible-screen reader + failure tails (G3)

`herdr.HerdrClient.agent_read_visible(target, *, lines=200) -> str` — identical contract to
the existing `agent_read` (raw runner call, `""` on any failure) but `--source visible`:
`recent-unwrapped` is rejected by herdr while an agent is unsettled (`agent_not_idle`,
observed live 2026-08-23), and failure-path agents are definitionally unsettled.

In `runner.py`, a best-effort `_capture_visible_tail(...)` reads the screen through it, writes
`{run_id}.tail.txt` next to the report when non-empty (OSError-swallowed), and returns the
text so §3.2 can scan without a second read. The success path keeps its existing
`recent-unwrapped` tail write untouched — settled agents can read scrollback, and their
behavior is already verified.

### 3.4 Config: `failure_markers` (G2/G4)

- `Job.failure_markers: tuple[str, ...] | None` — default `None` (= use
  DEFAULT_FAILURE_MARKERS).
- Declared on `Job` (`config.py`) as a shared job key, so `defaults.yaml` can set it; validated as a
  list of non-empty strings when present.
- `jobs.yaml` on the Pi needs no change; the key exists so a future job can carry
  provider-specific markers (and so the §8 provider-switch hook has somewhere to hang).
- Schema documented in plan-v1.md §2's annotated example and `deploy/jobs.example.yaml`.

## 4. Files touched (phase 1)

- `src/herdr_routines/herdr.py` — add `agent_read_visible`.
- `src/herdr_routines/runner.py` — `_reap_failed_run_pane`, `_capture_visible_tail`,
  `_matched_failure_marker`, DEFAULT_FAILURE_MARKERS, reap call sites, marker-skip guard.
- `src/herdr_routines/config.py`, `config_file.py` — `failure_markers` plumbing/validation.
- `tests/test_herdr.py` — argv assertion for `--source visible`; ""-on-error contract.
- `tests/test_agent_run.py`, `tests/test_runner.py` — reap matrix (one test per row of §3.1's table, including the two
  negative rows); tail-before-close ordering; close-failure-swallowed (never-raises);
  quota classification incl. marker-in-prompt skip; regression test replaying the 08-23 shape
  (settle timeout + quota screen → pane_close called exactly once, nothing after it);
  ScriptedClient extended with `agent_read_visible` + a scripted screen.
- `tests/test_config.py` — `failure_markers` validation (absent → None; bad types rejected;
  per-job override beats defaults).
- `docs/failure-reaping.md` — this file.
- `docs/plan-v1.md` §2 — annotated-schema line for the new key.
- `deploy/jobs.example.yaml` — commented example of the new key.

No changes: `tick.py` (skip logic becomes correct once runs stop leaking agents),
`history.py`, `schedule.py`, `cli.py`, systemd units (TimeoutStartSec=9600 unchanged),
README (has no key-level config reference; plan-v1 §2 is the schema home).

## 5. Edge cases

- **Close race** — the agent settles between screen-read and `pane_close`: closing a settled
  own-run pane is still correct (the old stale-reap would do exactly that next run).
- **pane_close itself fails** — warning logged, outcome unaffected; worst case degrades to
  today's behavior instead of improving on it. Manual recipe stays in §7.
- **Server down at tail/reap time** — HerdrCliError is swallowed inside
  `agent_read_visible` (returns "") and the best-effort reap wrapper respectively; the
  failure record still lands (execute_run's never-raises contract, plan-v1 §4).
- **Marker in prompt** (see §3.2) — that marker is inert for the run; remaining markers still
  apply. With the default set this requires authoring a prompt containing "Free usage
  exceeded", which the schema notes warn against.
- **quota_exhausted is a plain failure** — notification (sound=request), non-zero tick exit,
  systemd marks the unit failed, same as every failed run. No special-casing.

## 6. Testing notes (per plan-v1 §7 tiers)

Tier-2 fakes assert exact argv (`["herdr","agent","read",<name>,"--source","visible",
"--lines","200"]`). Tier-3 runner tests use the existing FakeHerdrClient pattern, extended
with a scripted screen-read return so classification tests are deterministic. The regression
test pins the incident: prompt → HerdrCliError(code=timeout) → outcome failed/quota-exhausted
→ `pane_close` called once → no further `agent` calls after the close.

## 7. Rollout & ops

1. PR from `failure-reaping`, stacked on `roadmap-now-next-later` (#24 carries the roadmap
   structure this spec references); squash-merge per repo ruleset. Because #24 merges by
   squash, this PR opens against the #24 branch and must be rebased onto `main` after #24
   lands (standard stacked-on-squash dance).
2. Pi deploy: `git -C ~/projects/herdr-routines pull --ff-only && uv sync && uv run
   herdr-routines validate` (validate re-checks jobs.yaml against the unit's TimeoutStartSec).
3. Evidence: one real overnight cycle; history.jsonl should show terminal records with
   `reason` populated and no `skipped (agent_name_live)` streaks the morning after.
4. Manual recovery recipe (pre-phase-2, kept for reference): `herdr agent list` →
   `herdr agent send-keys <name> esc` → `herdr workspace close <id>`; worktrees under
   `~/.herdr/worktrees/<repo>/auto-*` are safe to remove via `git worktree remove` from the
   primary clone when their branches hold nothing unmerged.

## 8. Phase 2 (shipped 2026-08-26 — mid-run fast-fail watchdog)

Phase 2 shipped per `docs/pipeline/runs/20260826T031438Z/spec.md` (design, false-positive
guards, and the seven-test acceptance matrix live there). Shape: `agent_prompt_wait`'s
blocking wait is replaced on the prompt-settle path only by
`HerdrClient.agent_prompt_wait_with_watchdog` — the `herdr agent prompt --wait` child runs
under Popen while a ~30 s loop polls `agent_read_visible` + `_matched_failure_marker`.
Guards: high-specificity markers only (no duration heuristic), marker-in-prompt skip reused
verbatim, two-consecutive-poll stability gate before any kill, poll failures inert.
On a confirmed match: child terminated (TERM → grace → KILL, never raising), the detection
poll's screen persisted as `{run_id}.tail.txt`, `_close_run_pane`, then
`RunOutcome(state="failed", reason="quota_exhausted")` — within ~poll interval + stability
grace instead of at `timeout_ms`. A killed delivery is never retried (`PROMPT_RETRY_DELAYS_S`
stays limited to provably-early EmptyResponse only): one delivery, one terminal record.

Cost accepted: the wait loop stops being a single auditable syscall-shaped call (the
double-prompt safety analysis in `_is_retryable_prompt_error` gets harder to keep provably
correct) — mitigated by pinning the exact poll argv in tier-2 tests and an explicit test that
a kill never triggers a retry delay.

Provider/model switching on quota exhaustion shipped 2026-08-31 as a scoped v1 (single
`fallback_model` retried once, not the full ordered failover list) — see issue 022 and §9.

## 9. Phase 3 (shipped 2026-08-31 — single fallback_model retry)

`Job.fallback_model: str | None`, a shared job key (unlike `model`, so one
`defaults.yaml` entry covers every job sharing a provider's free-tier pool) and validated the
same way as `model` (string or null, only for `agent_kind` in `MODEL_SELECTABLE_KINDS`: claude, codex, opencode).

In `tick._process_job`, when the primary `execute_run` settles `state="failed",
reason="quota_exhausted"` and `job.fallback_model` is set and differs from `job.model`, the
job is retried exactly once via `dataclasses.replace(job, model=job.fallback_model)` under a
fresh run_id (`make_run_id(f"{job.name}-fallback", result.occurrence)`) — a new pane/agent,
not a resume of the wedged one. Both attempts get their own terminal `history.jsonl` record;
the fallback's "running" record carries `extra={"reason": "fallback_retry", "primary_run_id":
...}` so the two are traceable to each other. No retry for any other failure reason, and no
retry-of-the-retry (one fallback attempt, matching PROMPT_RETRY_DELAYS_S's "one delivery, one
terminal record" philosophy elsewhere in this doc).

The fallback shares the first attempt's `timeout_ms` (issue 118): it gets what is left of it,
counted from the dispatch, and its own start comes out of that too. With less than 5 minutes left
(or half the limit, if that is less) it is not started: the run ends as `quota_exhausted` and the
row's `error` says why.

Deliberately deferred (YAGNI, issue 022's log): an ordered multi-entry failover list and a
per-fallback `agent_kind` override. Revisit if quota exhaustion recurs on the fallback
provider too.

## 10. Phase 4 (shipped 2026-09-19 — same wedge, on `kind: pipeline`'s orchestrator)

Real incident: `feature-pipeline`'s 2026-09-19T050000Z run wedged the same way §1 describes,
but on the orchestrator itself. `pipeline-launch.sh` had no watchdog — it did one blocking
`herdr agent prompt --wait --timeout <deadline_ms>` (7h) — so the quota dialog burned the
entire deadline before `settle_status` was even checked, at which point it was always
`working`, never `blocked`/`idle`/`done`. §8's Python-side `agent_prompt_wait_with_watchdog`
doesn't apply here: the launcher is a detached bash script under `systemd-run --user`, not
`runner.execute_run`.

Ported the same two pieces to the bash launcher, ~30s poll cadence
(`PIPELINE_LAUNCH_POLL_INTERVAL_S`, mirrors `WATCHDOG_POLL_INTERVAL_S`) and env-overridable
for tests:

- **Fast-fail watchdog (§8's shape, shell version):** `herdr agent prompt --wait` now runs
  backgrounded; a loop races a `sleep "$POLL_INTERVAL_S"` against it via `wait -n` (reaping
  whichever finishes first — a naive `kill -0`-then-`sleep` loop leaves the prompt job a
  zombie forever visible to `kill -0`, spinning indefinitely) and polls `herdr agent read
  --source visible` for `--failure-marker` text (same `job.failure_markers` config,
  `pipeline_flow._build_pipeline_launch_argv` passes it through; defaults to `agent_run.DEFAULT_FAILURE_MARKERS`). Same two-consecutive-poll stability gate as §8. On a confirmed match: the
  wait job is killed, and the stub report's `## Outcome:` line reads `failed
  (quota_exhausted)` instead of the generic `failed` — pointing tick at the actual reason
  instead of the `orchestrator_failed` catch-all.
- **fallback_model retry (§9's shape, pipeline version):** `tick._process_pipeline_job`
  recognizes `quota_exhausted` in a reconciled report's Outcome line and, when
  `job.fallback_model` is set and the failing run wasn't itself already a fallback attempt
  (`extra.reason == "fallback_retry"`), relaunches immediately in the same tick via the new
  `_launch_pipeline_run` helper (factored out of the scheduled Decision.RUN dispatch, now
  shared by both call sites) under a fresh `make_run_id(job.name, now)` — a distinct bare
  timestamp, not `f"{job.name}-fallback-..."`: the pipeline's bare run_id also names the
  worker agents (`pl-<N>-<bare_run_id>`, capped at 32 chars) and the worktree/`state.json`
  path, so it must stay a plain timestamp rather than growing a suffix. Bounded to one retry
  the same way as §9, via the `fallback_retry` marker instead of a run_id substring.

`feature-pipeline`'s live `fallback_model` already comes from the shared `defaults.yaml`
entry §9 added (`openrouter/nvidia/nemotron-3-ultra-550b-a55b:free`) — no config change was
needed to enable this, only the tick/launcher plumbing above.

**Superseded (2026-10-10):** the orchestrator agent and the bash watchdog are gone (issue 056
phase B moved the stage loop into `pipeline-run`), and the stage models are pinned in
`pipeline_stages.py`, so the relaunch's `--model` reached nothing and it reran every stage on
the same exhausted Zen models. A confirmed quota marker now resumes that stage's session on
its `StageSpec.fallback_model`, inside the run, and tick no longer relaunches a
`quota_exhausted` pipeline run. `job.fallback_model` is inert for `kind: pipeline`.

## 11. Phase 5 (issue 109 — the same fallback on gated and audit jobs)

§9 covered routine jobs only, so a `fallback_model` in the shared `defaults.yaml` did nothing for a
fix worker or an audit. `agent_run.run_agent_with_fallback` now runs every one of those agents: PR
and event fix workers, the `target: base` fix worker, the audit agent and the audit fix worker.

- **Trigger:** the agent ended on the quota wall, and `fallback_model` is set and differs from
  `model`.
- **Same place:** the second agent works in the first one's worktree, so it starts from whatever
  was left there. Its prompt opens with a note that says so.
- **One time limit:** both agents share the job's `timeout_ms` (an audit agent, `audit.timeout_ms`),
  so the run is no longer than before. The second agent's start is included. With too little of it
  left, no second agent starts.
- **Work already done:** each agent the wall stopped is asked about once, with or without a
  `fallback_model`. One whose work is complete is `settled`, and gets no second agent:
  - a PR or event worker that finished, when its settle gates all pass. A killed one skips the
    gates;
  - a `target: base` fix worker, when it wrote its report;
  - an audit agent, when its manifest loads;
  - an audit fix worker, when its branch has an open PR. When GitHub cannot be read the wall
    stands, and a second agent then starts although a PR may exist.
- **What the code cannot see:** the second agent's note says the first may have pushed a branch,
  opened a PR or replied on GitHub, and to look there before doing any of it again.
- **No attempt spent:** an audit fix row that is `quota_exhausted` gives its findings their attempt
  back, so walls never suppress a finding (issue 105).
- **A second agent's own failure costs an attempt:** it got its prompt, so it was a try, and not
  counting it would repeat a broken fallback without end. A provider whose wall text is not known
  belongs in the job's `failure_markers`.
- **One record:** the row is the second agent's, with `fallback_model` set. An audit row that
  names the fix worker keeps the audit agent's in `audit_fallback_model`. A wall that stands after
  both is `quota_exhausted`. A gated job then waits as before; an audit job has no wait, because
  its cron is its wait and every wall notifies. A second agent that never got a prompt leaves the
  first one's result, with the reason added to `error`.

`validate` warns about a `fallback_model` that can never be used.

## Appendix: 2026-08-23 incident timeline

- 05:30:14 fitted-implementer starts; prompt attempt 2/3 at 05:30:28 (early EmptyResponse
  retry); blocks on settle-wait against the quota modal.
- 07:00:28 implementer fails `agent_prompt_failed` (90-min timeout). PID survives.
  Same tick: fitted-pr-review reaps yesterday's *settled* pane (wC:p1) — the mechanism working
  exactly as designed, and exactly not far enough — starts, retries at 07:00:42, hits the same
  modal.
- 08:00:42 pr-review fails `agent_prompt_failed` (60-min timeout). PID survives.
- 08:00→17:20 every five minutes: both jobs `skipped (agent_name_live)` (~110 skipped ticks).
- 17:26 manual recovery (esc ×2, close wE/wF); worktrees clean; ticks return to `not due`.
