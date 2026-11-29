# Stage 6 — Code review

Run the `code-review` skill against PR `$PR_NUMBER`: read its `SKILL.md` and follow steps 1 to 7. Use `code-review` itself, not `code-review-claude-no-autopost` or any other variant. No one is present to confirm, so proceed without waiting for approval.

The pipeline opened this PR on purpose for you to review. Do not skip it as an automated or obviously-fine PR (the skill's step 1). If step 6 leaves no verified findings, do not stop there: write the clean review below.

## Instead of the skill's step 8: write the review to a file

Do not post anything to GitHub, and do not change the PR's labels. The pipeline posts your review on the PR, fills in the commit SHA and adds the label itself. Never call `gh api …/reviews`, `gh pr review` or `gh pr comment`.

Write the review as JSON to `$REVIEW_FILE`, with the file-writing tool rather than a shell heredoc:

```json
{
  "body": "### Code review\n\nFound N blocking issue(s) and M non-blocking note(s).\n\nGenerated with OpenCode, model `<model id>`.",
  "comments": [
    {"path": "src/pkg/file.py", "line": 42, "body": "**[blocking]** Brief description. (<source>: \"<quote>\")\n\nhttps://github.com/{owner}/{repo}/blob/{sha}/src/pkg/file.py#L41-L43"},
    {"path": "tests/test_file.py", "line": 17, "body": "**[non-blocking]** Brief description. Verified real but low-impact (<reason>)."}
  ]
}
```

- `body` must contain the summary line `Found N blocking issue(s) and M non-blocking note(s).` with the real counts, even when they are zero. A review without it is not posted, and the run fails.
- Each verified finding goes in `comments`, with `path` repo-relative and `line` the line number on the new side of the diff. Each comment's `body` starts with `**[blocking]**` or `**[non-blocking]**`.
- A finding with no single line to anchor it goes in `body` instead, with its tag.
- With no verified findings, `comments` is `[]` and `body` is the summary line with both counts at 0, followed by the skill's "No issues found" text.

You are done once the file is written and `python3 -m json.tool $REVIEW_FILE` prints it without an error.
