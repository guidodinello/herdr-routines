# Roadmap

v1 (time-triggered jobs, YAML config, run history, systemd deployment, notifications via
`herdr notification show` — relayed off-box by the separately installed `herdr-push` plugin)
covers the core loop and is considered done — see [`docs/plan-v1.md`](docs/plan-v1.md) and the
README's Status section.

Items are grouped by horizon (**Now / Next / Later**) rather than version numbers: version
framing (v1.5/v2) buys nothing for a single-user tool with no external consumers. Promote
items as their gates clear; park brand-new ideas in the Parking Lot first.

All horizons are curated into per-item files under
[`docs/process/issues/`](docs/process/issues/) — this document is a one-liner
index (pattern matches `~/projects/PENDING.md`); the full description, update
log, and acceptance criteria live in the issue file.

**Status, priority and gate live only in each issue file's frontmatter**
(`status:`, `priority:`, `gate:`) — this index never repeats them, so it can't
drift (`tests/test_roadmap_index.py` enforces that, and that every issue file is
linked here). Query them directly, e.g. `rg -l "status: open" docs/process/issues/`
for the buildable backlog, `rg "^gate:" docs/process/issues/` for what each item
waits on, or `herdr-routines pick-feature`.

Most Next/Later items originally shared one gate — **the Pi deployment
running real jobs for a few weeks**. As of 2026-08-27 that gate is
considered met (several days of clean nightly runs) and those time-gated
items were promoted. Items gated on an *unmade design decision*, not on
elapsed time, say so in their file's `gate:`.

## Now

Pipeline work; no real-run evidence required.

- **Overnight feature-pipeline orchestrator (POC)** — 4 real dogfood runs so
  far. → [`004-overnight-feature-pipeline-poc.md`](docs/process/issues/004-overnight-feature-pipeline-poc.md)
- **Pipeline never gates on CI: a red PR passes every stage** — Gate 3 only
  ran `pytest`; nothing called `gh pr checks` or read `statusCheckRollup`, so
  a PR with failing `ruff format --check`/`ruff check` still got
  `## Outcome: ok` (hit on PR #81). →
  [`034`](docs/process/issues/034-gate-ci-checks.md)
- **Gate 6 measures blocking-count, not reply coverage — unanswered threads
  pass** — Stage 6's contract is fix-and-reply-to-every-thread; the gate only
  checked for a `[blocking]`-tagged thread, so an unfixed, unanswered
  non-blocking thread still passed (PR #81). →
  [`035`](docs/process/issues/035-gate6-reply-coverage.md)
- **`babysit-prs` can never fix a pipeline PR: worktree collision on the
  retained branch** — Its per-PR worktree checkout collided with the
  orchestrator's deliberately-retained `auto/pipeline-*` worktree, so it
  couldn't touch the 20+ PRs it exists to catch. →
  [`036`](docs/process/issues/036-babysit-worktree-collision.md)
- **`pipeline-launch.sh` never inspects settle status: a blocked
  orchestrator looks like success for 8h** — `--wait` exited 0 for a blocked
  settle same as idle/done, and the pane-close cleanup trap destroyed the
  diagnostic screen before anything captured it. →
  [`037`](docs/process/issues/037-launcher-blocked-settle.md)
- **Move the orchestrator's mechanical steps into code** — Phase A (PR #137):
  pre-flight runs in code (`pipeline-prepare`); agents keep only the judgment
  stages. Supersedes issue 052 and the "Code-level pipeline gates" Parking Lot
  item. →
  [`054`](docs/process/issues/054-orchestrator-mechanical-steps-to-code.md)
- **Orchestrator stage loop and stage 4 in code** — Phases B and C of 054
  (PR #141): the stage loop and stage 4 (push + PR) moved out of the
  orchestrator session into `pipeline-run`. →
  [`056`](docs/process/issues/056-orchestrator-stage-loop-in-code.md)
- **Pipeline bookkeeping in code, CI gate with a fix loop, test authoring split
  from implementation** — Stage-3 bookkeeping moves into `pipeline-run`; the PR
  is gated on `scripts/ci-check.sh` with a bounded fix loop. →
  [`059`](docs/process/issues/059-pipeline-bookkeeping-in-code.md)
- **Gate 6 fails a clean review, so stage 7 never runs** — the gate needs a
  literal `[blocking]` tag, which a review that finds 0 blocking issues never
  writes. Its non-blocking threads stay unanswered and the PR stays blocked
  (PR #211). → [`069`](docs/process/issues/069-gate6-fails-clean-reviews.md)
- **`babysit-prs` records a fix worker as done when it left uncommitted
  changes** — every retry is then refused on the dirty worktree, and each
  refusal uses up an attempt until the PR hits `max_attempts_exceeded` (PR #211).
  → [`070`](docs/process/issues/070-fix-worker-done-with-uncommitted-changes.md)
- **Post-run verify gates as a job field** — each `kind` hard-codes its own
  "did it work" check, or has none: a `routine` fitted reviewer was recorded done
  after posting nothing on fitted #839, and `gated` fix workers have the same gap
  (070). A `verify:` list usable by every kind, starting with `review_posted`; phase A
  of splitting trigger / target / payload / proof out of `kind`.
  → [`071`](docs/process/issues/071-post-run-verify-gates.md)
- **Target selectors for routine jobs** — phase B of 071: code picks what a routine
  job acts on (`selector: oldest_unreviewed_pr`) and records the run `skipped` when
  there is nothing, instead of the agent choosing in prose and phase A's gate failing
  idle runs. → [`073`](docs/process/issues/073-routine-target-selectors.md)
- **Manual `run` takes the scheduled path** — `herdr-routines run` skips
  `fallback_model`, retry, history and notification, and dispatches `gated`/`review`
  jobs as plain prompts. One shared dispatch function for the tick and `run`.
  → [`074`](docs/process/issues/074-manual-run-parity.md)
- **Triggers as job config** — phase C of 071: `trigger:` with cron, polled events and
  on-request runs (Telegram `/job <name>`), each run recording what fired it.
  → [`075`](docs/process/issues/075-triggers-as-job-config.md)
- **`kind: review` as a routine with a selector** — the last review-only dispatch
  (cross-repo search, several targets per run, per-repo checkouts) becomes a
  multi-target selector plus routine fan-out.
  → [`076`](docs/process/issues/076-review-kind-as-routine-with-selector.md)
- **Gated `github_event` checks as `trigger.event`** — one event mechanism instead of
  two: such a job loads as `trigger.event` (config sugar), polls every tick, and keeps
  014's per-event attempt budget plus 070's dirty-worktree rule.
  → [`077`](docs/process/issues/077-gated-github-event-checks-as-event-triggers.md)
- **Verify gates for event fix workers** — 070 covered PR targets only.
  → [`078`](docs/process/issues/078-verify-gates-for-event-fix-workers.md)
- **Long runs block scheduled ticks** — a manual or request run holds the tick lock for
  its whole duration. → [`079`](docs/process/issues/079-long-runs-block-scheduled-ticks.md)
- **issue-refinement number collisions** — next id from main plus open PRs, in code.
  → [`080`](docs/process/issues/080-refinement-issue-number-collisions.md)

Earlier items, kept as issue files for history: plugin manifest
([`001`](docs/process/issues/001-plugin-manifest.md), PR #29), worktree GC
dry-run ([`002`](docs/process/issues/002-worktree-gc-dry-run.md), PR #28),
status CLI table view ([`003`](docs/process/issues/003-status-cli-table-view.md),
PR #41/#43), failure reaping phase 2 watchdog
([`005`](docs/process/issues/005-failure-reaping-phase-2-watchdog.md), PR #47),
autonomous task selection / `pick-feature`
([`013`](docs/process/issues/013-autonomous-task-selection.md), PR #46),
Telegram plugin replacement
([`023`](docs/process/issues/023-replace-herdr-push-telegram.md), 2026-08-25).

Bugs found while running real jobs: tests reading host disk state
([`038`](docs/process/issues/038-tests-depend-on-host-disk.md)), a dead run
orphaning its picked issue ([`040`](docs/process/issues/040-dead-run-orphans-picked-issue.md)),
pick-feature's flip wedging repo sync ([`041`](docs/process/issues/041-pick-flip-blocks-repo-sync.md)),
digest listing disabled jobs as failing ([`046`](docs/process/issues/046-digest-reports-disabled-jobs-as-failing.md)),
the orchestrator wedging on a bare `herdr-routines`
([`050`](docs/process/issues/050-orchestrator-wedges-on-bare-herdr-routines.md)),
a blocked agent name wedging its recurring job
([`051`](docs/process/issues/051-blocked-agent-name-wedges-recurring-job.md)),
the pipeline launching with nothing to build
([`052`](docs/process/issues/052-pipeline-launches-with-no-feature-to-build.md)),
and a run of worktree GC fixes — pipeline exclusion
([`039`](docs/process/issues/039-gc-pipeline-exclusion-too-coarse.md)), squash-merge
detection ([`042`](docs/process/issues/042-gc-squash-merge-detection.md)), delete
matching dry-run ([`043`](docs/process/issues/043-gc-delete-matches-dry-run.md)), age
threshold ([`044`](docs/process/issues/044-gc-delete-age-threshold.md),
[`047`](docs/process/issues/047-gc-age-defeated-by-noncommitting-branches.md)),
orphaned worktree entries ([`045`](docs/process/issues/045-gc-leaves-orphaned-worktree-entries.md))
and the orphan scan's repo scoping
([`048`](docs/process/issues/048-gc-orphan-scan-hardcoded-to-herdr-routines.md)).

## Next

Promoted on 2026-08-27 (the shared "few weeks of real runs" gate is
considered met). One-liner index; full detail in the issue file.

- **Split `jobs.yaml` into `jobs.d/<name>.yaml`** — directory-discovered, one
  file per job + sibling `defaults.yaml`; scripted single-job edits and
  disable-by-rename instead of editing a block in a monolith. PR #61,
  2026-08-31; Pi live config migrated to `jobs.d/`. →
  [`006`](docs/process/issues/006-jobs-dir-per-file.md)
- **Approval path for `blocked` runs** — one actionable notification →
  approve the pending permission prompt from the phone; no auto-approve
  escape hatch. →
  [`007`](docs/process/issues/007-approval-path-blocked-runs.md)
- **Retries on failure** — opt-in, per-job, only for a declared whitelist of
  transient failure `reason`s; never for non-idempotent jobs. →
  [`008`](docs/process/issues/008-retries-on-failure.md)
- **Notification policy per job** — `always` / `on-failure` / `on-finding`;
  default to one terminal-state ping, not per-step noise. →
  [`009`](docs/process/issues/009-notification-policy-per-job.md)
- **Daily digest** — one morning summary of terminal states + report links.
  → [`010`](docs/process/issues/010-daily-digest.md)
- **Pane/session retention policy** — capture the transcript to the history
  log before closing the pane; document the retention window. →
  [`011`](docs/process/issues/011-pane-session-retention-policy.md)
- **Worktree GC, delete half** — PR #49. Human-invoked
  `gc --delete`/`--prune` acting on the dry-run's own output; never
  unattended. → [`012`](docs/process/issues/012-worktree-gc-delete-half.md)
- **Pi `/tmp` tmpfs hygiene** — PR #81. Age-based cleanup of leaked
  agent-runtime `.so` + pytest artifacts that filled the 2 GB RAM-backed
  `/tmp` and stalled agent starts. →
  [`027`](docs/process/issues/027-tmp-hygiene.md)
- **pick-feature: skip issues with an open pipeline PR** — so a later launch
  never re-picks the feature an in-flight run already has an open PR for
  (006 collision, 2026-08-31). →
  [`028`](docs/process/issues/028-pick-feature-skip-open-prs.md)
- **Issue refinement job (Parking Lot → PR)** — automate promoting a Parking
  Lot idea into a refined issue via a bounded author→reviewer loop (product
  refinement vs the pipeline's implementation refinement), delivered as an
  open PR for the human to merge; nightly 22:00, `opencode` only. →
  [`029`](docs/process/issues/029-issue-refinement-job.md)
- **Fetch+fast-forward every job's repo before every run** — PR #72.
  Generalized `ensure_repo` to sync plain `repo:` jobs too, not just
  `repository:`-managed ones (PR #69 had branched 2 days / 6 PRs behind
  `main`). → [`030`](docs/process/issues/030-sync-repo-before-every-run.md)
- **Pipeline stall watchdog** — PR #73. Automates G-4's manual
  "morning checklist" into a routine that detects a stalled/dead
  orchestrator past `deadline_epoch` and kills the orphaned worker. →
  [`031`](docs/process/issues/031-pipeline-stall-watchdog.md)
- **One-shot nudge before `no_report` failure** — give an agent that settled
  idle/done with no summary file one bounded follow-up prompt to write it,
  before the run is declared failed; `no_report` was 5 of 9 recent `fitted-*`
  job failures, and a whole-job retry (issue 008) can't safely apply since
  re-running risks duplicate side effects. →
  [`032`](docs/process/issues/032-nudge-before-no-report-failure.md)
- **Capture a diagnostic tail on `blocked`, not just other failure paths** —
  PR #77. Blocked settles save a screen tail like every other failure path
  in `execute_run` (3 real blocked failures had left zero diagnostic
  evidence). →
  [`033`](docs/process/issues/033-capture-tail-on-blocked.md)

- **Split dispatch flows out of `tick.py`; table-drive `config._build_job`** —
  the two least maintainable spots the 2026-10-19 code-health audit found. →
  [`060`](docs/process/issues/060-split-tick-and-table-drive-build-job.md)
- **Tick's pipeline in-flight guard should check systemd unit liveness** — the
  watchdog learned it in PR #187; tick still trusts heartbeat staleness alone. →
  [`061`](docs/process/issues/061-tick-in-flight-guard-unit-liveness.md)
- **Tests for `tick.py`'s review and audit dispatch flows** — the largest
  untested blocks in the audit's coverage run. →
  [`062`](docs/process/issues/062-tick-dispatch-flow-tests.md)
- **Verify `systemctl --user` works inside the watchdog unit on the Pi** —
  operator check; if it fails, the watchdog never reaps. →
  [`063`](docs/process/issues/063-verify-watchdog-systemctl-on-pi.md)
- **Enforce the `HistoryExtra` schema on write** — #195's typed history payloads
  are opt-in; a `HistoryRecord` constructor would make a plain dict a type error. →
  [`064`](docs/process/issues/064-enforce-history-extra-on-write.md)
- **Type the remaining `Any` boundaries** — telegram_spawn's alias helpers, the
  `auto_fix` runner seam and `GithubEvent.payload`, left over from the type-health
  audit. →
  [`065`](docs/process/issues/065-type-remaining-any-boundaries.md)
- **Runner seam as a `Protocol`** — five modules type the subprocess runner as
  `Callable[..., X]`, which hides each parameter list from mypy. →
  [`081`](docs/process/issues/081-runner-seam-protocol.md)
- **Review select mode as a `Literal`** — config validates it, then every
  consumer gets a plain `str`. →
  [`082`](docs/process/issues/082-review-select-mode-literal.md)
- **Typed Telegram spawn aliases** — the consumer re-stringifies and re-defaults
  a validated `WorkspaceMode`. →
  [`083`](docs/process/issues/083-telegram-alias-typed-record.md)
- **Close `_WorkerFailed.reason`** — a plain `str` that retry-attempt counting
  compares against string constants. →
  [`084`](docs/process/issues/084-worker-failed-reason-literal.md)
- **Is 0 valid for timeouts and worker limits?** — four config fields accept 0
  while their siblings require a positive value. →
  [`085`](docs/process/issues/085-config-zero-valued-limits.md)
- **Enforce `search_prs`'s 100-result ceiling** — the bound lives only in a
  comment. →
  [`086`](docs/process/issues/086-search-prs-limit-bound.md)
- **Unhashable config values raise `TypeError`** — a list or mapping in an
  enum-like field (`workspace: []`) ends `validate` and `tick` in a traceback
  instead of a `ConfigError`. →
  [`087`](docs/process/issues/087-unhashable-config-value-raises-typeerror.md)
- **Retries for every job kind, backed off across ticks** — `retry_attempts` works
  only for routines and retries back-to-back; a single DNS failure cost
  `audit-type-health` a week. →
  [`088`](docs/process/issues/088-retries-ignored-outside-routines.md)
- **opencode 2's "what's new" dialog** — blocks input after an upgrade, so the next job
  can stall. →
  [`089`](docs/process/issues/089-opencode2-whats-new-dialog.md)
- **opencode 2 `--auto`** — decide whether herdr-routines may ever auto-approve. →
  [`090`](docs/process/issues/090-opencode2-auto-permissions-flag.md)
- **Failure markers on opencode 2 screens** — quota/API-error text was collected from
  opencode 1. →
  [`091`](docs/process/issues/091-opencode2-failure-markers.md)
- **`agent_prompt_stalled` after an opencode 2 start** — expected gone; confirm over a week. →
  [`092`](docs/process/issues/092-opencode2-prompt-stalled-after-start.md)
- **Week-long watch for `agent_prompt_stalled` after an opencode 2 start** — the offline
  readiness fix is in; production confirmation is a hand check on the Pi, kept out of the
  nightly pipeline. →
  [`099`](docs/process/issues/099-opencode2-prompt-stall-week-watch.md)
- **Unknown opencode model ids fail late** — `session.create` accepts them silently. →
  [`093`](docs/process/issues/093-opencode-unknown-model-preflight.md)
- **opencode 2 jobs end while background subagents run** — the parent goes idle, so the run
  is filed failed. →
  [`094`](docs/process/issues/094-opencode2-background-subagents-early-done.md)
- **opencode 2 renamed `opencode export`** — a quota-blocked pipeline stage never reaches
  `fallback_model`. →
  [`095`](docs/process/issues/095-opencode2-session-export-renamed.md)
- **Real Zen quota screen on opencode 2** — the 091 screens came from a stub upstream;
  confirm what the TUI shows for Zen's real 429 wording. →
  [`096`](docs/process/issues/096-zen-quota-screen-wording.md)
- **Capture a real Zen quota tail** — done: the real screen is a `Free limit reached` modal,
  now a default marker with its verbatim fixture. →
  [`097`](docs/process/issues/097-capture-real-zen-quota-screen.md)
- **Stage 6 review posted by code** — the fallback reviewer wrote a clean review and failed
  three posts on a hand-typed SHA; the agent now writes a file and code posts it. →
  [`098`](docs/process/issues/098-stage-6-review-posted-by-code.md)
- **Zen's daily-cap notice** — done: `You've used today's free messages` is a default marker,
  so those runs now reach `fallback_model`. →
  [`100`](docs/process/issues/100-zen-daily-free-messages-marker.md)
- **Skip release PRs in the review selector** — `oldest_unreviewed_pr` skips only drafts and
  bot PRs, so the release PR fitted#1448 took three review runs; let it skip by label. →
  [`101`](docs/process/issues/101-oldest-unreviewed-pr-skip-labels.md)
- **Routine review jobs: post the fallback model's review from code** — on 2026-12-11 two
  fallback review runs swapped the label and wrote "no issues found" but posted nothing
  (`verify_failed:review_posted`); 098 fixed this for stage 6 only. →
  [`102`](docs/process/issues/102-fallback-review-not-posted.md)
- **Move the Pi's review job prompts to the review-file contract** — done: every Pi review job
  that verifies `review_posted` uses the file contract; #380 fixed the token that could not read
  checks. →
  [`103`](docs/process/issues/103-pi-review-prompts-file-contract.md)
- **Retry cap for every job kind** — only routines respect `retry_attempts`; gated, audit and
  pipeline jobs run again on every tick while a failure lasts. →
  [`104`](docs/process/issues/104-retry-cap-non-routine-kinds.md)
- **Honest outcomes for gated jobs** — a quota outage uses up a PR's fix attempts for good,
  some failures never notify, and the summary can contradict the record. →
  [`105`](docs/process/issues/105-gated-outcomes-and-attempt-budget.md)
- **`babysit-prs` and failed Actions checks** — it reads a field that Actions checks do not
  have, so red CI looks healthy; gate 7 also asks for replies to threads stage 7 never saw. →
  [`106`](docs/process/issues/106-failed-actions-checks-unseen.md)
- **One owner for a pipeline run after a reboot** — the tick files it as failed and the
  watchdog then resumes it. →
  [`107`](docs/process/issues/107-pipeline-run-after-reboot.md)
- **Digest and `status` against the tick** — a healthy pipeline is listed as missed, and event
  jobs show as due. →
  [`108`](docs/process/issues/108-digest-status-due-and-running.md)
- **One module that runs an agent in a pane** — five copies today; `fallback_model` starts to
  work for gated and audit jobs. →
  [`109`](docs/process/issues/109-agent-run-module.md)
- **One module for facts read from GitHub** — seven modules parse the same payloads by their
  own rules. →
  [`110`](docs/process/issues/110-github-facts-module.md)
- **One module for a pipeline run's state** — `state.json` is parsed in eight places. →
  [`111`](docs/process/issues/111-pipeline-run-state-module.md)
- **One answer to whether a job is due and how long it may run** — the tick, the digest,
  `status` and `list` each work it out. →
  [`112`](docs/process/issues/112-due-and-run-limits-module.md)
- **One module for how a run ends** — record, notification, retry and attempt count are decided
  again in 67 places. →
  [`113`](docs/process/issues/113-run-endings-module.md)
- **Job types apart from the config parser** — `config.py` holds both, and the rules of
  `validate` live in the CLI. →
  [`114`](docs/process/issues/114-config-types-and-validate-rules.md)
- **Event-gated jobs on demand** — `run` and `/job` start the PR health gate instead of polling
  the job's events, and a poll with nothing new notifies every five minutes. →
  [`115`](docs/process/issues/115-event-gated-job-runs-and-polls.md)
- **A daily job on the day the clocks go back** — it runs twice in a zone that changes its
  clocks. →
  [`116`](docs/process/issues/116-daily-job-twice-when-clocks-go-back.md)
- **A target that keeps showing a quota marker** — it gets a new worker about once an hour without
  end, because a wall costs no attempt. →
  [`117`](docs/process/issues/117-repeated-quota-walls-on-one-target.md)
- **A routine's fallback and the time budget** — it gets a second full `timeout_ms`, and `validate`
  counts one. →
  [`118`](docs/process/issues/118-routine-fallback-outside-time-budget.md)
- **One way to prepare a fix worker's worktree** — PR and event workers each have a copy of the
  steps. →
  [`119`](docs/process/issues/119-one-way-to-prepare-a-fix-workers-worktree.md)
- **One rule for the state directory** — it is written out in seven modules. →
  [`120`](docs/process/issues/120-one-rule-for-state-dir-and-agent-name.md)
- **Fix attempts that never started an agent** — they use up a PR's or an event's budget, and not
  counting them would repeat a permanent failure without end. →
  [`121`](docs/process/issues/121-attempts-that-never-started-an-agent.md)
- **What an event watermark was read with** — a job whose repository, `match` or trusted authors
  change takes no new baseline. →
  [`122`](docs/process/issues/122-event-watermark-does-not-record-how-it-was-read.md)
- **Keys and flags nobody reads on a pipeline** — `prompt_file` is required and the tick passes
  five launcher flags from the time an agent ran the pipeline. →
  [`123`](docs/process/issues/123-unread-prompt-file-and-launcher-flags.md)
- **A retried pipeline run** — it picks another issue than the run it replaces. →
  [`124`](docs/process/issues/124-pipeline-retry-picks-another-issue.md)
- **An event run started by a poll** — nothing is written until its worker ends, so a killed one is
  told by nobody and starts again. →
  [`125`](docs/process/issues/125-polled-event-run-leaves-no-trace.md)
- **The pipeline's own check and CI's hooks** — the check skips them, so a line a hook rewrites
  fails CI once the PR is open. →
  [`126`](docs/process/issues/126-pipeline-check-skips-ci-hooks.md)
- **Launcher flags nobody passes** — kept for one deploy after 123, because the launcher can be a day
  newer than the tick. →
  [`127`](docs/process/issues/127-launcher-still-accepts-unread-flags.md)
- **A PR or review worker that gets the tick killed** — it uses up no attempt, so its target is
  started again without end. →
  [`128`](docs/process/issues/128-killed-tick-costs-a-pr-or-review-no-attempt.md)
- **A base gate that keeps showing a quota marker** — it gets a worker about once an hour for good. →
  [`129`](docs/process/issues/129-base-gate-quota-wall-loop.md)
- **Attempts of a re-pointed event job** — they are counted by an id without the repository. →
  [`130`](docs/process/issues/130-event-attempts-do-not-name-the-repository.md)
- **The tree and report of an event worker** — two jobs can share a tree, and a second pass can be
  credited with the first one's report. →
  [`131`](docs/process/issues/131-event-workers-share-a-tree-or-a-report.md)
- **A busy checkout and an event job** — every poll writes a row. →
  [`132`](docs/process/issues/132-busy-checkout-row-on-every-event-poll.md)
- **The run limit and an agent's waits** — it leaves some out, so a slow run can be called stale. →
  [`133`](docs/process/issues/133-run-limit-misses-waits-of-an-agent-run.md)
- **A fallback that was not started** — a gated or audit row does not say why. →
  [`134`](docs/process/issues/134-row-does-not-say-why-no-fallback-ran.md)
- **A cron that never fires** — `validate` accepts it, then `status` fails for every job. →
  [`135`](docs/process/issues/135-cron-that-never-fires-breaks-status.md)
- **`match.author` in the wrong letter case** — it never matches, and nothing says so. →
  [`136`](docs/process/issues/136-match-author-in-the-wrong-case-never-matches.md)
- **`run <pipeline> --run-id`** — it says it resumes the run, but starts again. →
  [`137`](docs/process/issues/137-manual-pipeline-run-id-does-not-resume.md)
- **The weekly cleanup and `HERDR_PLUGIN_STATE_DIR`** — the script ignores the variable. →
  [`138`](docs/process/issues/138-weekly-gc-ignores-the-state-variable.md)
- **The daily wait after quota walls** — walls of separate outages add up, and a nightly job can skip
  a night. →
  [`139`](docs/process/issues/139-daily-quota-wait-starts-too-easily.md)
- **A base gate and launches that fail** — a launch that started no agent uses up an attempt. →
  [`140`](docs/process/issues/140-base-gate-counts-launches-that-started-no-agent.md)
- **An audit's fix worker that never started** — its findings lose an attempt. →
  [`141`](docs/process/issues/141-audit-launch-failure-spends-the-findings.md)
- **A review that can never start** — it is launched on every run and tells each time. →
  [`142`](docs/process/issues/142-review-launch-failures-have-no-limit.md)
- **A PR whose head commit is unknown** — it is skipped on every run and nobody is told. →
  [`143`](docs/process/issues/143-pr-without-a-head-is-never-told.md)
- **A run by hand and a PR out of attempts** — the run does not say why it left the PR alone. →
  [`144`](docs/process/issues/144-manual-run-is-silent-about-a-spent-pr.md)
- **An event job on opened issues** — it starts with the newest, so an old one can wait for good. →
  [`145`](docs/process/issues/145-event-job-starts-with-the-newest-issue.md)
- **A base gate or audit that kills the tick** — it is started again without end. →
  [`146`](docs/process/issues/146-killed-base-gate-or-audit-costs-nothing.md)
- **The checks for a live worker** — one on PR 70 also holds back PR 7, and an idle one holds back nothing. →
  [`147`](docs/process/issues/147-live-worker-checks-match-too-much-and-too-little.md)
- **Review agents after a reboot** — they are not closed and keep their memory. →
  [`148`](docs/process/issues/148-review-agents-stay-after-a-reboot.md)
- **A cron with `R`** — its time is drawn again at every read. →
  [`149`](docs/process/issues/149-random-cron-is-drawn-at-every-read.md)
- **One broken job file** — `status` lists no job and the digest is not sent. →
  [`150`](docs/process/issues/150-one-broken-job-file-hides-the-others.md)
- **A review that failed in a run that was killed later** — nobody is told. →
  [`151`](docs/process/issues/151-failed-review-is-lost-when-the-run-is-killed.md)
- **`run --run-id` after a kill** — a launch that fails early gives the attempt back. →
  [`152`](docs/process/issues/152-run-id-after-a-kill-gives-an-attempt-back.md)
- **Edits of a killed event worker** — the message names the event but not the folder. →
  [`153`](docs/process/issues/153-edits-of-a-killed-event-worker-are-not-named.md)
- **A PR or review given up too early** — its agent may still be working on it. →
  [`154`](docs/process/issues/154-target-given-up-while-its-agent-still-works.md)

## Later

Curated into issue files 2026-08-27. Time-gated items were promoted; items
gated on an unmade design decision say so in their file's `gate:`.

- **Autonomous task selection for the pipeline** — `pick-feature` + the
  `docs/process/issues/` structured layer (PR #46); self-*scheduling* is out
  of scope. → [`013`](docs/process/issues/013-autonomous-task-selection.md)
- **Auto-fix pull requests (standing job)** — PR #50. Watches CI + review
  threads on `auto/*` PRs a routine opened, dispatches capped fix workers. →
  [`015`](docs/process/issues/015-auto-fix-pull-requests.md)
- **`repository: <git-url>` job field** — PR #68. herdr-routines owns the
  clone lifecycle (clone-if-missing, fetch+fast-forward each run). →
  [`016`](docs/process/issues/016-repository-git-url-job-field.md)
- **Auto-fix standing job: checks + target (unified gate model)** — PR #56.
  Generalizes the auto-fix job around one model — a job runs an agent,
  `checks` optionally gate it, any failure spawns the fix agent — so
  `babysit-prs` and a repo-hygiene lint/typecheck job are the same job
  shape. →
  [`025`](docs/process/issues/025-gate-trigger-standing-job.md)
- **Unify routines + pipeline into one gated-workflow model** — PR #79. First
  increment: the pipeline schedules as a dispatched job in `tick` instead of
  its own detached `systemd-run` launcher; stages stay prompt-hardcoded. →
  [`026`](docs/process/issues/026-pipeline-as-routine.md)
- **One gated-workflow engine, `kind` as the single dispatch key** —
  Follow-up to 026: routines and the pipeline share one engine. →
  [`049`](docs/process/issues/049-unify-routines-pipeline-as-one-gated-workflow-engine.md)
- **Model selection per job beyond claude/opencode** — Extend `model` to
  another `agent_kind` + a validate-time existence check. →
  [`018`](docs/process/issues/018-model-selection-per-job.md)
- **Log rotation** — Size/age rotation of `history.jsonl` + opt-in reports
  prune. → [`021`](docs/process/issues/021-log-rotation.md)
- **API / webhook trigger** — PR #162, 2026-10-15. Shipped as the
  poll-based `github_event` gate check (`prs:labels` | `issues:opened` |
  `ci:failed`), generalizing issue 015's gh-api polling; no listener, no tunnel.
  Since 077 the gated check form loads as `trigger.event`. →
  [`014`](docs/process/issues/014-api-webhook-trigger.md)
- **Docker image for trivial multi-host setup** — PTY-in-container worry
  resolved; waits on a secret-injection + image-architecture decision, and no
  live demand (hp migration paused). →
  [`017`](docs/process/issues/017-docker-image.md)
- **Concurrency beyond the single tick lock** — `history.jsonl` (2026-08-28)
  shows median 14s start delay, no starvation — the single tick lock is
  working as intended. → [`019`](docs/process/issues/019-concurrency-beyond-tick-lock.md)
- **Web / TUI dashboard** — CLI inspection is enough so far; the friction
  trigger hasn't been hit. → [`020`](docs/process/issues/020-web-tui-dashboard.md)

## Explicitly out of scope for now

- Connectors (MCP/skill config) — CLI agents already carry whatever they're configured with;
  no equivalent needed.
- A hosted/cloud environment equivalent to Claude's sandbox — this always runs on the Pi.

## Parking lot

Anything else noticed while actually running jobs — add a bullet here, promote to
Now/Next/Later once it's clear it's worth designing properly. Curated into issue
files 2026-08-27.

- **Switch provider/model on quota exhaustion** — PR #65. Per-job
  `fallback_model` retried once on a classified `quota_exhausted` settle;
  free-tier OpenCode quota modals are the dominant real failure mode. →
  [`022`](docs/process/issues/022-switch-model-on-quota-exhaustion.md)
- **Replace the herdr-push Telegram plugin** — `herdr.push` removed. The
  live bot is `relay/herdr_telegram.py` from the `guidodinello/herdr-remote` fork,
  not the `cokekitten/herdr-telegram-bridge` plugin first recorded (not installed;
  see issue 024's 2026-10-16 log). Residual laptop `herdr.push` cleanup is logged
  in the file. →
  [`023`](docs/process/issues/023-replace-herdr-push-telegram.md)
- **Spawn a session on the fly from Telegram** — PR #163, 2026-10-15.
  `/run <alias>` / `/start <alias>` from the one allowlisted chat starts an agent
  in a fresh worktree (or the checkout, `workspace: root`) via the
  `spawn-from-telegram` entrypoint, which the bridge must call per inbound
  message (see `deploy/README.md`). →
  [`024`](docs/process/issues/024-spawn-session-from-telegram.md)
- **Review `@me` PRs across repos** — PR #159, 2026-10-15; ships disabled as
  `deploy/jobs.d/review-my-prs.yaml`. A cross-repo `kind: review` job: one batched `gh` search for open PRs authored by me
  (or `review-requested`) across all repos, one worktree per dispatched PR, one
  posted review each. Distinct from `babysit-prs` (issue 015), which only watches
  PRs a routine itself opened (`auto/*`); that `auto/` slice is excluded here too,
  so pipeline PRs aren't reviewed twice. The design's hard part is that a review
  has no self-clearing gate: a content marker plus a per-`owner/repo#N` attempt
  budget is what makes it a finite loop. 2026-08-30 brainstorm. →
  [`055`](docs/process/issues/055-review-me-prs-across-repos.md)
- **Audit skills as report→diff gate jobs** — Phase A and B, 2026-10-10.
  New `kind: audit` jobs run an audit skill/command in a throwaway worktree, parse
  the findings manifest it writes to `$ROUTINE_FINDINGS`, and diff it against a
  per-job ledger: one fix worker is dispatched only for *new*, *regressed* or
  still-queued findings, so a stable pre-existing backlog never re-opens a PR.
  Phase A (PR #156) landed the config, manifest contract and the diff/ledger half
  (`findings.py`); phase B,
  [`058`](docs/process/issues/058-audit-fix-worker.md), runs the audit and
  dispatches the fix worker. Turns fitted's audit
  skills (`type-health`, `ui-ux-review`, `accessibility-review`, `fix-ignores`,
  `discover-conventions`, `improve-codebase-architecture`, `api-gap-audit`) into
  scheduled jobs. Builds on issue 025's gate model ("all checks pass → free").
  2026-08-30 brainstorm. →
  [`057`](docs/process/issues/057-audit-skills-as-report-diff-gate-jobs.md)
- **Release/update strategy for herdr-routines + plugins** — The runner
  fast-forwards itself to CI-green `main` nightly (self-update timer,
  [`053`](docs/process/issues/053-runner-checkout-self-update.md)),
  with [`docs/process/pi-update-runbook.md`](docs/process/pi-update-runbook.md)
  as the manual fallback. Plugins, the herdr CLI and `jobs.yaml` stay
  explicit, never auto-mutated. 2026-08-30 brainstorm.
- **Code-level pipeline gates (prompt → enforcement)** — folded into
  [`054`](docs/process/issues/054-orchestrator-mechanical-steps-to-code.md),
  whose phase B runs each stage's gate in code instead of trusting the
  orchestrator prompt. First slice landed 2026-09-07 (PR #109): `tick`
  reconcile enforces the G-17 stage-independence gate
  (`validate_stage_sessions`). 2026-08-30 brainstorm.
- **Inspect-only CLI for review candidates** — a read-only subcommand that runs
  the `kind: review` job's candidate scan and prints every PR it found with the
  reason it would or would not be dispatched, without spawning anything.
  Answers "why didn't it review PR X?". Deferred in issue 055 → [`066`](docs/process/issues/066-inspect-only-review-candidate-cli.md)
- **Close issue 057's two open review notes** — layer the write-ahead ledger
  ordering test (criterion 9) between the pure `apply_diff` test and a
  tick-level one, and add a criterion plus test asserting the shape of the
  `gate` values and the history `extra` fields. Left open when 057's refine
  loop hit its cap. →
  [`067`](docs/process/issues/067-close-issue-057-s-two-open-review-notes.md)
- **Stable finding `id` from the audit skills** — without it, same-kind
  findings in one file collapse into one fix dispatch (issues 057, 058). The
  skills live in the target repo. Gate: the audit ledger holds real findings
  that collide.
- **Quota fallback chain and `agent_kind` override** — more than one
  `fallback_model`, tried in order (issue 022). Gate: a single fallback model
  proves insufficient.
- **`pick-feature --check`** — a read-only mode that also reclaims stale
  claims (issue 052). Gate: the current behaviour gets annoying in practice.
- **Resume a pipeline run whose orchestrator died** — the stall watchdog only
  kills a dead run and reports it as not resumed (issue 031). Now that
  `pipeline-run` owns the stage loop and persists resumable state, restart the
  run from its last completed stage instead, or at least write a partial report.
  Deferred in issue 031 and `docs/pipeline/design.md`. →
  [`068`](docs/process/issues/068-resume-a-pipeline-run-whose-orchestrator-died.md)
- **Missed-run alert in the digest** — flag an enabled job whose last run is
  well past its own schedule ("should have run, didn't"), shown separately from
  failures. Suggested and deferred in issue 046; reads only the existing
  history, reports and job config.
  → [`072`](docs/process/issues/072-missed-run-alert-in-the-digest.md)

House rule: anything a plan document explicitly defers ("out of scope", "v2 item", "deferred
to v1.5") gets a bullet here the day the plan lands, with its gate — so no deferred work lives
only inside `docs/`.
