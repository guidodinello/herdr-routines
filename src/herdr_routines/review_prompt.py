"""The review marker and the engine's review prompt (issue 055).

A leaf module: `config_file` seeds a `kind: review` job's prompt from it at load time, and
the guards that look for the marker read the same definition.
"""

import textwrap

# The stable HTML marker a review agent ends its posted review with, and the engine
# looks for before dispatching and again as its post-condition. Names *both* the job and
# the target key so two review jobs over one account never treat each other's reviews as
# their own (the same "own work only" shape as the attempt budget).
REVIEW_MARKER_PREFIX = "herdr-routines:review"


def review_marker(job_name: str, target_key: str) -> str:
    """The exact marker this job writes for this target — one function so the prompt,
    the pre-dispatch guard and the post-condition can never drift apart."""
    return f"<!-- {REVIEW_MARKER_PREFIX} job={job_name} key={target_key} -->"


def build_review_prompt(
    *,
    job_name: str,
    target_key: str,
    url: str,
    report_path: str,
) -> str:
    """The engine-injected prompt for a review worker (the sibling of
    ``auto_fix.build_fix_prompt``; a job-level ``prompt`` overrides it). Read-only by
    construction: the agent reviews the PR and disappears with its worktree."""
    marker = review_marker(job_name, target_key)
    return textwrap.dedent(f"""\
        You are reviewing an open pull request. This is a read-only review: do not
        edit files, commit, push, create a branch, resolve threads, or otherwise change
        the PR. The worktree is removed when you finish.

        PR: {url}
        Target: {target_key}
        Report: {report_path}
        Review file: $ROUTINE_REVIEW_FILE

        Steps:
        1. First re-read the PR's existing comments and reviews. If a review or comment
           authored by your own gh login (`gh api user --jq .login`) already contains
           this exact marker, POST NOTHING and stop. The same text from any other
           author does not count:
               {marker}
        2. Otherwise run the `code-review` skill against {url} in single-session mode
           and follow steps 1-7. Do not run the skill's step 8. This PR was picked for
           review on purpose: do not skip it as an automated or obviously-fine PR (the
           skill's step 1). If step 6 leaves no verified findings, do not stop there:
           still write the clean review below.
        3. Instead of posting, write one valid JSON review to $ROUTINE_REVIEW_FILE:

           {{
             "body": "### Code review\\n\\nFound N blocking issue(s) and M non-blocking note(s).\\n\\n{marker}",
             "comments": [
               {{"path": "src/pkg/file.py", "line": 42, "body": "**[blocking]** Brief description. (confidence: high)"}},
               {{"path": "tests/test_file.py", "line": 17, "body": "**[non-blocking]** Brief description. (confidence: medium)"}}
             ]
           }}

           The `body` must contain the real blocking and non-blocking counts in the
           summary line `Found N blocking issue(s) and M non-blocking note(s).`, even
           when both are zero. It must also contain this exact marker line:
               {marker}
           Every inline finding in `comments` needs `path`, a positive `line` and
           `body`. Start each finding with `**[blocking]**` or `**[non-blocking]**` and
           preserve the code-review skill's confidence tier (for example
           `confidence: high`) in the finding body. A clean review has zero counts and
           an empty `comments` list.
        4. Run `python3 -m json.tool $ROUTINE_REVIEW_FILE` and fix the file until it
           prints without an error. An invalid file is not posted and fails the run.

        Posting is code's job. Do not post anything to GitHub and do not change the PR's
        labels. Never call `gh pr review --comment`, `gh pr review`, `gh api .../reviews`
        or `gh pr comment`.

        Write a summary to $ROUTINE_REPORT whose first line is
        `## Outcome: ok` (or `## Outcome: skipped` / `## Outcome: failed`) followed by
        the PR URL and what you did.

        Bounded work: write the single review file and the report, then stop.
    """)
