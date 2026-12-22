# Application Security Audit

**System:** herdr-routines
**Date:** 2026-10-19
**Auditor:** Claude Code (claude-opus-5-5)
**Scope:** Full static analysis of `src/herdr_routines/` (commit `c6e2d13`) plus the pipeline stage prompts (`docs/pipeline/stages/`) and the `address-pr-comments` skill that stage 7 delegates to. Covered: trust boundaries, subprocess sinks, filesystem deletion, deserialization, secrets, the Telegram spawn intake, and every place GitHub-sourced text reaches an unattended agent. Live GitHub settings for `guidodinello/herdr-routines` were queried (visibility, ruleset, interaction limits, token scopes on the laptop). The Pi's live `jobs.yaml`, its agent permission config and the herdr-remote Telegram bridge are **not** in this repo and were not assessed.

Prior docs under `docs/*/audits/` are design reviews of the pipeline spec, not security audits, so there are no remediated findings to carry forward.

## Overall Assessment

The classic injection surface is handled well. No call uses `shell=True`. YAML loads go through `safe_load`, the Telegram spawn path only ever passes argv elements and fails closed, and every deletion path skips symlinks. The real exposure is **indirect prompt injection**. The repo is public, and text written by any GitHub user, such as review-thread bodies, issue titles and PR titles, is pasted into prompts for unattended agents that can commit, push and call `gh` with the owner's token. In the `pr_health` auto-fix path, that same third-party comment is also what triggers the run. The most important action is to drop every GitHub-sourced item whose author is not the repo owner (or an allowlisted login) **in code, before dispatch**, rather than trusting the agent to judge "validity".

## Attack Surface Map

There are no HTTP routes. The entry points are the process triggers and the external data each one pulls in.

### Entry Points

| Entry point | Trigger | Who can write the input | Notes |
|---|---|---|---|
| `herdr-routines tick` | systemd timer | Operator (`jobs.yaml`) + GitHub data the jobs poll | Main dispatcher. Reads GitHub every tick. |
| `herdr-routines spawn-from-telegram --text --chat-id` | herdr-remote bridge (out of repo) | Any member of the allowlisted chat | Allowlist checked before any parse or herdr call (`telegram_spawn.py:191-196`) |
| `herdr-routines self-update` | daily systemd timer | Anyone who can land a commit on `origin/main` | Fast-forwards the runner to a CI-green SHA (`self_update.py:249`) |
| `herdr-routines watchdog` / `digest` / `gc` / `prune` | systemd timers / operator | Local state files only | Local, operator-owned |
| Local CLI (`run`, `validate`, …) | Operator shell | Operator | Trusted |

### User Input → Dangerous Sinks

| Input source (who writes it) | Sink | Location | Sanitized |
|---|---|---|---|
| Review-thread first comment, **any GitHub user** | Fix-agent prompt (edit/commit/push/resolve) | `auto_fix.py:572-627` → `build_fix_prompt` `:667` | **NO** (no author filter) |
| Any unresolved review thread, **any GitHub user** | Dispatch trigger for the fix agent | `auto_fix.py:521`, `is_eligible` `:630` | **NO** |
| Unresolved inline threads + review summaries, **any non-bot user** | Stage-7 agent (fix, commit, push, reply) | `docs/pipeline/stages/stage-7.md:3` → `address-pr-comments` SKILL.md:56-66 | **PARTIAL** (bots only) |
| Issue title, **any GitHub user** | Event-agent prompt ("make the changes they call for") | `auto_fix.py:1394-1435` → `build_event_fix_prompt` `:1522` | **PARTIAL** (`match.author` optional) |
| PR `headRefName` / title from **fork PRs** | `git worktree add`, event-agent prompt | `tick.py:1600-1660`, `auto_fix.py:1310-1392` | **NO** (no fork guard on event or `pr_health` paths) |
| Third-party PR diff/comments | Stage-6 / review-job agent (posts a review) | `stage-6.md`, `build_review_prompt` `auto_fix.py:831` | NO, but read-only instructions; forks skipped in `review_scan.py:107` |
| Open-PR titles/bodies, **any user** | Claim / refinement de-dup decisions | `pick_feature.py:59,211,316`, `issue_refinement.py:63,183` | NO (regex on free text) |
| Telegram `/run` text + chat id | `herdr worktree/tab create`, `agent start` argv | `telegram_spawn.py:119-269` | YES (allowlist + anchored regexes, argv only) |
| `jobs.yaml` `command:` checks | `subprocess.run(shlex.split(...))` | `auto_fix.py:998` | Trusted operator input, no shell |
| Leaked files in `/tmp`, state dir | `rmtree` / `unlink` / `rmdir` | `tmp_hygiene.py:61-89`, `reports_prune.py:168-188`, `gc.py:707-711` | YES (symlink skip, top-level only, `rmdir` for orphans) |

## Findings

### CRITICAL

None confirmed. H-1 escalates to CRITICAL if the Pi runs a `pr_health` (auto-fix) job against this public repo. That can't be verified from here (see I-9).

### HIGH

**H-1: Third-party review comments both trigger and instruct the auto-fix agent**
- Location: `src/herdr_routines/auto_fix.py:521` (`_has_unresolved_threads`), `:572` (`fetch_thread_bodies`), `:667` (`build_fix_prompt`), dispatch at `src/herdr_routines/tick.py:1855`
- Finding: Any unresolved review thread makes a PR eligible, and the first comment of each thread (truncated to 200 chars) is embedded verbatim under "Unresolved review threads". Neither step looks at the comment's author. The prompt then tells the agent to "Fix the code to address the CI failures and review feedback", commit, `git push`, and resolve threads via `gh api graphql`. Retries go up to `max_attempts_per_target`.
- Risk: `guidodinello/herdr-routines` is **PUBLIC** (verified via `gh repo view`), and interaction limits are off (`{}`). Any GitHub account can comment on an open `auto/*` PR. That comment causes a dispatch on the next tick and becomes instructions for an unattended agent running on the host with the owner's `gh` token. If that token is a broad one, a successful injection could change account settings or reach every personal repo. (Since fixed: the Pi uses a fine-grained PAT limited to the target repos.) The `main` ruleset requires a PR with **0 approvals** and has no bypass actors, so the agent can open *and merge* its own PR once checks pass (see M-3 for the deploy chain). LLM compliance is probabilistic, and that is the only remaining barrier.
- Recommendation: In `fetch_thread_bodies` and `_has_unresolved_threads`, request `comments.nodes.author { login }` and count only threads whose root author is in an explicit allowlist (default: the authenticated login from `GhClient.current_user()` plus configured reviewer logins/bots). Drop everything else **before** eligibility, so outsiders can't trigger a run. Wrap the remaining bodies in clearly delimited "untrusted data" fences in the prompt as defense in depth, not as the control.

**H-2: Pipeline stage 7 delegates comment triage to a skill that only filters bots**
- Location: `docs/pipeline/stages/stage-7.md:3`. Filtering logic is in `~/.claude/skills/address-pr-comments/SKILL.md:56-66`.
- Finding: Stage 7 runs `address-pr-comments`, which fetches all unresolved inline threads and review summaries. It skips only `author_association == "BOT"` / `[bot]` logins, outdated positions and threads already replied to. Third-party human comments are kept and judged by the agent itself ("assess their validity"), which then fixes, commits and pushes.
- Risk: Same injection as H-1, against the live nightly pipeline on this public repo. The window is narrower: the attacker has to comment between stage 5 (PR opened) and stage 7. The trigger is not attacker-controlled, but the content is. The stage-6 reviewer can't serve as a gate either, because it is a bot-less same-account review.
- Recommendation: Have the stage-7 prompt (or the pipeline in code, before stage 7) pass an explicit author allowlist, and change the skill to skip roots whose `author_association` is not `OWNER`/`MEMBER`/`COLLABORATOR` unless the login is allowlisted. Prefer the code-side filter: `pipeline_run` can fetch the threads, compute the allowed thread IDs, and substitute them as `$THREAD_IDS`.

### MEDIUM

**M-1: `github_event` polling has no fork guard and an optional author match**
- Location: `src/herdr_routines/auto_fix.py:1279-1293` (`_event_matches`), `:1310-1435` (`prs:labels`, `ci:failed`, `issues:opened`), `:1522` (`build_event_fix_prompt`). Config at `src/herdr_routines/config.py:1160-1192`.
- Finding: `match` is optional for all three queries. `issues:opened` with no `author` (or with only a `label`, which needs triage rights) seeds the agent with any user's issue title and instructs it to "make the changes they call for", open a branch and `gh pr create`. `ci:failed` and `prs:labels` never check `headRepository`/`isCrossRepository`. The fork PR's attacker-chosen `headRefName` is then passed to `git worktree add <path> <head_ref>` **against the upstream clone** (`tick.py:1638-1652`). If a same-named local branch exists, such as a live `auto/pipeline-*` branch, `_find_existing_worktree` reuses that checkout (`tick.py:1605`). The agent then works and pushes on the *owner's* branch under a fork PR's title.
- Risk: A config-dependent path for an outsider to dispatch a code-writing agent. `review_scan._skip_reason` (`review_scan.py:107`) already rejects forks, so the control exists but isn't applied here.
- Recommendation: Add `headRepository { nameWithOwner }` / `isCrossRepository` to both PR queries and drop cross-repo PRs, as `review_scan` does. In `config.py`, reject an `issues:opened` or `ci:failed` check with no `author` (or require an explicit `match.author: "*"` opt-in).

**M-2: `pr_health` accepts any bot on branch-prefix alone and skips the fork check**
- Location: `src/herdr_routines/auto_fix.py:441-478`
- Finding: `list_open_prs` keeps a PR when `is_bot` is true and `headRefName` starts with `branch_prefix`, whatever the bot's identity or repository. No `headRepository` check is made.
- Risk: A third-party GitHub App/bot (or one installed on a fork) that names its branch `auto/...` is treated as herdr-routines-originated and gets a fix agent. Combined with H-1, its own review comments then steer that agent.
- Recommendation: Replace `is_bot` with an allowlist of bot logins in config, and add the same cross-repo guard as M-1.

**M-3: Attack chain from an agent-writable branch to deployed runner code**
- Location: `src/herdr_routines/signing.py:107` (`resign_unsigned_branch`), `src/herdr_routines/self_update.py:249`, and the `main` ruleset (`required_approving_review_count: 0`, `bypass_actors: []`, `required_signatures`)
- Finding: These are three individually reasonable controls that weaken each other. (1) `signing.py` re-signs every unsigned commit in `base..branch` with the host key, so "verified signature" no longer means a human wrote it. (2) The ruleset requires a PR but no approval, so the owner-token agent can merge its own PR once checks pass. (3) `self_update` fast-forwards the runner to any CI-green `main` daily.
- Risk: A successful H-1/H-2 injection can go from comment to signed commit, self-merge, and the Pi running attacker code the next day without any human seeing it. Each link is real, but the chain depends on the agent following a multi-step injected plan.
- Recommendation (revised 2026-10-19): Deny `gh pr merge` and the merge API/mutations in the host's unattended agent allowlists (#180). The two original recommendations were withdrawn: an approval rule on `main` can't work while agents push as the owner (an author can't approve their own PR, and an owner bypass also covers the agents), and scoping re-signing to the run's own SHAs adds nothing once only the run's agents or the owner can push to `auto/*`. The structural fix, a separate agent identity plus a required approval, is tracked as low priority in #199.

### LOW

**L-1: Anyone can block issue picking/refinement with a PR body**
- Location: `src/herdr_routines/pick_feature.py:59,211,316`, `src/herdr_routines/issue_refinement.py:63,183`
- Finding: Claim reconciliation and refinement de-dup regex-scan the titles/bodies of **all** open PRs (`issues?\s+(\d+)`, `Refines-Parking-Lot:`), including forks.
- Risk: An outsider can open a PR mentioning "issue 12" and stop the pipeline from ever picking issue 12, or from refining a parking-lot slug, until the PR is closed. Integrity/DoS only.
- Recommendation: Filter `gh pr list` to `author:@me` (or `headRepository == repo`) before parsing.

**L-2: Telegram allowlist authorizes a chat, not a person**
- Location: `src/herdr_routines/telegram_spawn.py:145-156`, `src/herdr_routines/config.py:809`
- Finding: `is_authorized` compares `chat_id`. If the allowlisted chat is a group, every member can `/run` an agent against any aliased checkout.
- Risk: Low today if the bot is used in a 1:1 DM. It becomes a session-spawn grant to the whole group if that ever changes.
- Recommendation: Also pass and check `from.id` (`--user-id`) against an `allowed_user_ids` list, or document that `allowed_chat_id` must be a private chat (positive ids).

**L-3: `git worktree add` receives a remote-supplied ref without `--`**
- Location: `src/herdr_routines/tick.py:1640-1652`
- Finding: `event.head_ref` comes from GitHub and is passed positionally with no `--` separator.
- Risk: Git ref-format rules forbid a leading `-` in branch names, so option injection is not practical today. This is defense in depth only.
- Recommendation: Validate `head_ref` with `git check-ref-format --branch` (or an anchored regex) and insert `--` before positional args.

### INFO

**I-1: Positive control: no shell anywhere.** Every `subprocess.run`/`Popen` takes an argv list. There is no `shell=True`, no `os.system`, and `command:` checks go through `shlex.split` (`auto_fix.py:998`).

**I-2: Positive control: hardened Telegram intake.** The order is verb → auth → parse → map. The allowlist fails closed when unset (`config.py:809-816`), aliases come from an explicit map, the alias regex `[a-z][a-z0-9_-]*` and the model regex (no leading `-`) are anchored, and the refusal text leaks neither the alias map nor the chat id (`telegram_spawn.py:76`).

**I-3: Positive control: safe deserialization.** YAML loads use `yaml.safe_load` everywhere, and JSON parsing is type-checked field by field.

**I-4: Positive control: symlink-safe deletion.** `tmp_hygiene` and `reports_prune` skip symlinks and stay at the top level, `gc` orphans are removed with `rmdir` (empty only) or `unlink` (dangling symlink only), and `prune` requires `--yes`.

**I-5: Positive control: fail-closed self-update.** It ff-merges only the exact CI-gated SHA, rolls back with `reset --keep` on validation failure, and remembers rejected SHAs (`self_update.py:1-60`).

**I-6: Positive control: review jobs skip forks and are read-only by instruction** (`review_scan.py:96-108`, `build_review_prompt`).

**I-7: Positive control: no committed secrets.** The scan for provider key patterns, PEM blocks, Telegram bot tokens and `.env` files came back empty. Credentials are ambient (`gh`, SSH, GPG) and never handled by this code.

**I-8: Out of scope: Telegram bridge and reply-to-steer.** These live in the herdr-remote fork (`relay/herdr_telegram.py`). How the bridge invokes `spawn-from-telegram`, and how reply-to-steer authenticates, were not reviewed and should not be assumed safe.

**I-9: Not assessable statically: host config.** These can't be checked from the repo: the Pi's `jobs.yaml` (does a `pr_health` or `github_event` job target this public repo, and with which `match`?), the unattended agent permission allowlists (Claude/OpenCode), and the scopes of the Pi's `gh` token. Those three answers set the real severity of H-1, H-2 and M-1. A token without `admin:public_key` and without access beyond the target repos (for example a fine-grained PAT) would cap the blast radius sharply.

## Remediation Status (updated 2026-12-22)

Published after every item below was fixed or accepted and the runner was confirmed on code that
includes the fixes. The findings above describe the code as audited, not the current code.

| # | Status |
|---|---|
| H-1, H-2, M-2 | Fixed in #190 |
| M-1, L-3 | Fixed in #198 (L-3 = #179) |
| L-1, L-2 | Fixed in #202 (#177, #178) |
| M-3 | Host control in place: merge commands are denied to unattended agents (#180). Structural fix (#199) closed as an accepted risk on 2026-12-01 |
| I-9 | Done (#180). The host did run a `pr_health` job on this repo, so H-1 was reachable until #190; its token is now a fine-grained PAT without account permissions |

## Prioritized Remediation

### Address immediately
| # | Finding | Effort |
|---|---|---|
| H-1 | Author-allowlist review threads before eligibility and prompt building in `auto_fix.py` | Small |
| H-2 | Author filter for stage 7 (code-side thread-ID allowlist, or skill change) | Small |
| M-3 | Require 1 approval on `main`, or forbid `gh pr merge` in the agent allowlists | Tiny |
| I-9 | Check the Pi `jobs.yaml` and the token scopes; switch to a fine-grained PAT without `admin:public_key` | Small |

### Address within 30 days
| # | Finding | Effort |
|---|---|---|
| M-1 | Fork guard on `github_event` PR queries; require `match.author` for `issues:opened`/`ci:failed` | Small |
| M-2 | Bot-login allowlist plus a fork guard in `list_open_prs` | Small |
| M-3 | Scope re-signing to SHAs the run created | Medium |
| L-1 | Restrict claim/refinement PR scans to own PRs | Tiny |

### Address within 90 days
| # | Finding | Effort |
|---|---|---|
| L-2 | Per-user Telegram allowlist | Small |
| L-3 | Validate `head_ref`, add `--` separator | Tiny |
| — | Optional: enable "Limit to prior contributors" interaction limits on the public repo while unattended jobs run | Tiny |

## Sources

- [OWASP LLM01:2025 Prompt Injection](https://genai.owasp.org/llmrisk/llm01-prompt-injection/): indirect injection via external content; mitigations are privilege control and human approval for high-risk actions
- [GitHub Docs: Limiting interactions in your repository](https://docs.github.com/en/communities/moderating-comments-and-conversations/limiting-interactions-in-your-repository)
- Live repo state, queried 2026-10-19: `gh repo view` (PUBLIC), `gh api .../interaction-limits` (`{}`), `gh api .../rulesets` (`main`: pull_request with 0 approvals, required_signatures, required_status_checks, no bypass actors)

## Key Files Reference

| File | Security-relevant purpose |
|---|---|
| `src/herdr_routines/auto_fix.py` | PR/event selection, thread-body fetch, all engine-built agent prompts (H-1, M-1, M-2) |
| `src/herdr_routines/tick.py` | Dispatch loop; event worktree creation from `head_ref` (M-1, L-3) |
| `src/herdr_routines/review_scan.py` | The one path with a fork guard (reference implementation) |
| `docs/pipeline/stages/stage-7.md` | Stage 7 → `address-pr-comments` (H-2) |
| `src/herdr_routines/signing.py` | Automatic re-signing of agent commits (M-3) |
| `src/herdr_routines/self_update.py` | Auto-deploy of CI-green `main` to the runner (M-3) |
| `src/herdr_routines/telegram_spawn.py` | Remote spawn intake and allowlist (L-2, I-2) |
| `src/herdr_routines/config.py` | Validation of `github_event.match`, `telegram_spawn` (M-1, L-2) |
| `src/herdr_routines/pick_feature.py`, `issue_refinement.py` | Free-text PR parsing for claims (L-1) |
| `src/herdr_routines/tmp_hygiene.py`, `reports_prune.py`, `gc.py` | Filesystem deletion paths (I-4) |
