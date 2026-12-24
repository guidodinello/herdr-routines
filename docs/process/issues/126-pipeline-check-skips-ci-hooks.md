---
id: "126"
title: "The pipeline's own check skips the hooks CI runs"
status: blocked
priority: low
area: pipeline
gate: "`uv run pre-commit run --all-files` has been seen to work in the pipeline's clone on the Pi"
---

## Description

Before it pushes, the pipeline runs `scripts/ci-check.sh` as "the same checks CI runs" (059). Since
#251 CI's lint job also runs every pre-commit hook, in a step that is not in the script. So a line
that `pyupgrade` rewrites passes the pipeline's check and fails CI once the PR is open. Stage 7 is
told about it and can fix it. When a commit of stage 7 has such a line, nothing is left to fix it and
the run ends `failed` (`gate_ci_failed`).

`test_ci_check_script_matches_ci_workflow` does not notice: it looks for tool names in CI's steps, and
`pre-commit` is not one of them.

## Design

- `ci-check.sh` gets a `hooks` part. With no argument it runs first, because a hook rewrites the files
  it finds wrong and then fails. CI's step calls the part.
- The fix round needs nothing new: the hook's diff is in the output it is given, and the rewritten
  files are in the worktree.
- The test looks for `pre-commit` too.

## Acceptance

- `scripts/ci-check.sh` fails on a line that `pyupgrade` rewrites.
- No step of `ci.yml` names a tool.

## Log

- **2026-12-24**: filed when CI refused the first PR of issue 113 for four such lines.
