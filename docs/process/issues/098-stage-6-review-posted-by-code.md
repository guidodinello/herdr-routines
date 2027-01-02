---
id: "098"
title: "Stage 6 writes its review to a file; code posts it on the PR"
status: done
priority: high
area: pipeline
---

## Description

Run `20261128T050000Z` failed with `gate_6_failed` even though stage 6 had already done the review. deepseek hit Zen's 429, and the retry on `nvidia/poolside/laguna-xs-2.1` (session `ses_ddf5dec91ffegVTFala4p9yoIq`) reviewed PR #315 and found nothing. It then failed to post that review three times, all with `422 … $commitOID … invalid value`:

1. It used a quoted heredoc (`<<'EOF'`) with a literal `"commit_id": "HEAD_SHA_PLACEHOLDER"`.
2. It then retyped the head SHA by hand, twice. Both times it dropped the last character, giving 39 hex characters.

After that it printed "Let me try a different approach:" about 190 times and never posted again. It finished with the review in chat only.

PR #310 told the stage how to post. This failure is the step after that: building the `gh api …/reviews` call is mechanical work, and a small fallback model does it unreliably. The reviewing is judgment and stays with the agent. The posting moves into code.

## Design

- **Review file.** Stage 6 runs the `code-review` skill through step 7. Instead of step 8 it writes `$REVIEW_FILE` as JSON: `{"body": str, "comments": [{"path": str, "line": int, "body": str}]}`. The file is `pipeline-review.json` next to `state.json` in the run's worktree. That directory is already on opencode's `external_directory` allowlist, and the file is gitignored like `state.json`. Stage 6 is never swept, so the file cannot end up in a commit.
- **Stale files.** Code deletes the file before the stage starts, so a resumed run can't post an earlier attempt's review.
- **Posting.** After the stage settles, code reads and validates the file. The body must carry the skill's `Found N blocking issue(s)` summary, the phrase gate 6 accepts. Code then takes the head SHA from `gh pr view` and posts one `COMMENT` review.
- **422 fallback.** If a post that has inline comments fails, code retries once with those comments folded into the body as `path:line` items. Small models get line numbers wrong, and a line that isn't in the diff 422s the whole review. Gate 6 accepts the tier tags anywhere in a body, so the folded review still proves the tier structure.
- **Failures.** A missing file, an unparsable file or a body without the summary aborts the stage as `review_file_invalid`. A review that cannot be posted aborts it as `review_post_failed`. Each has a specific reason in the report, and nothing empty is posted.
- **Labels and header.** After a successful post, code adds the `reviewed` label. `babysit-prs` treats a PR with neither `reviewed` nor `ready-to-merge` as unreviewed, and stage 7 later adds `ready-to-merge`. Code never sets `ready-to-merge` here. A failed label add is a report note, not a failed run, because the review is already on the PR. Code also puts `### Code review` at the top of the body if the agent left it out: that header is how the `oldest_unreviewed_pr` selector tells a review from a comment.
- **Scope.** The shared `code-review` skill is unchanged. `babysit-prs` and `fitted-pr-review` still post through it. Only the pipeline prompt overrides step 8.

## Acceptance

- A stage 6 that writes a valid review file gets one review posted, with `commit_id` from `gh pr view`'s `headRefOid`, and gate 6 passes.
- A failed post that has inline comments is retried once with the comments folded into the body.
- A missing or invalid review file fails the run as `review_file_invalid`, and nothing is posted.
- A failed post with no comments, or a failed folded retry, fails the run as `review_post_failed`.
- A review file left over from an earlier attempt is deleted before stage 6 runs.
- A posted review gets the `reviewed` label and always carries the `### Code review` header.
- `scripts/ci-check.sh` is green.

## Log

- **2026-11-28**: filed from run `20261128T050000Z`. The transcript evidence is above. PR #315 is still unreviewed.
- **2026-11-28**: implemented. The fakes cover the logic. `RealGhClient.pr_review_create` (JSON on stdin through `--input -`) has not posted a real review yet, so this stays open until the first live stage 6 posts through it. Known residuals: comment permalinks still have the model type the SHA, but a wrong one only breaks the link and never causes a 422. A crash after the post and before `current_stage` is committed would post a second review when the run resumes.
- **2027-01-01**: live evidence. Run `20261129T050000Z` hit the same shape as the original failure: deepseek 429'd at stage 6 and the retry ran on `laguna-xs-2.1`. This time code posted the review on PR #318 (`### Code review`, `Found 0 blocking issue(s) and 0 non-blocking note(s).`), gate 6 passed and the run ended `ok`. The `status: done` flip came from that run's own bookkeeping, and this entry records the evidence for it. No pipeline run through 2027-01-01 has failed as `review_file_invalid` or `review_post_failed`.
