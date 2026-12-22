"""Read, validate and publish an agent-written code review.

The pipeline's stage 6 and routine review jobs share one contract: the agent writes a
review as JSON, while code validates it, resolves the PR's current head SHA, posts the
review and only then adds the ``reviewed`` label.  Keeping that contract here means the
pipeline and routine paths cannot disagree about the schema, the post payload or the
label ordering.

The module deliberately does not know how a run is reported.  Callers translate
``ReviewPublishError`` into their own failure vocabulary and decide what to do with the
non-fatal notes returned after a successful post.
"""

import json
import re
from collections.abc import Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Final, Literal

from herdr_routines.auto_fix import GhClient, ReviewRejectedError
from herdr_routines.gates import BLOCKING_SUMMARY_RE
from herdr_routines.verify import CODE_REVIEW_HEADER

# The pipeline's stage-6 filename.  Routine runs derive their filename from the report
# path instead, but keep the pipeline constant public so both paths use this module as
# the source of truth for the review-file contract.
REVIEW_FILE_NAME: Final = "pipeline-review.json"

# The label added only after a review has landed.
REVIEWED_LABEL: Final = "reviewed"

# The label a PR waiting for a review carries. Routine runs clear it with the post; the
# pipeline's own PRs never carry it.
PENDING_REVIEW_LABEL: Final = "pending-review"

# A GitHub object SHA.  The publisher refuses an unreadable or malformed head rather than
# posting a review against a commit id it did not resolve.
_HEAD_SHA_RE = re.compile(r"[0-9a-f]{40}")

PublishReason = Literal["review_file_invalid", "review_post_failed"]


@dataclass(frozen=True, slots=True)
class ReviewComment:
    """One inline finding in a review file."""

    path: str
    line: int
    body: str


@dataclass(frozen=True, slots=True)
class Review:
    """A validated review body and its inline findings."""

    body: str
    comments: tuple[ReviewComment, ...]


@dataclass(frozen=True, slots=True)
class PublishResult:
    """What one successful publish did.

    ``notes`` describes degradations that do not undo the successful post (for example a
    label that could not be added).  ``label_added`` says whether the label mutation
    itself succeeded.
    """

    body: str
    notes: tuple[str, ...]
    label_added: bool
    folded: bool


class ReviewPublishError(RuntimeError):
    """A review file that cannot be posted, with a machine-readable reason.

    ``post_attempted`` is False when the publisher failed before sending anything to
    GitHub, so a caller can tell "certainly not posted" from "may have landed".
    """

    def __init__(
        self, reason: PublishReason, detail: str, *, post_attempted: bool = False
    ) -> None:
        super().__init__(detail)
        self.reason: PublishReason = reason
        self.detail = detail
        self.post_attempted = post_attempted


def _invalid(path: Path, why: str) -> ReviewPublishError:
    return ReviewPublishError("review_file_invalid", f"{path}: {why}")


def read_review_file(path: Path) -> Review:
    """Read and validate one review file.

    The accepted shape is a JSON object with a string ``body`` containing the code-review
    summary and a list of inline ``comments``.  Each comment needs a non-empty ``path``,
    a positive integer ``line`` (booleans are not line numbers) and a non-empty ``body``.
    The ``### Code review`` header is added when the agent omitted it: selectors use that
    header to recognise a real review.
    """
    try:
        raw: object = json.loads(path.read_text())
    except FileNotFoundError:
        raise _invalid(path, "review file is missing") from None
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as e:
        raise _invalid(path, str(e)) from e

    if not isinstance(raw, dict):
        raise _invalid(path, "not a JSON object")

    body = raw.get("body")
    if not isinstance(body, str) or not BLOCKING_SUMMARY_RE.search(body):
        raise _invalid(path, "body has no `Found N blocking issue(s)` summary line")

    entries = raw.get("comments", [])
    if not isinstance(entries, list):
        raise _invalid(path, "comments is not a list")

    comments: list[ReviewComment] = []
    for entry in entries:
        if not isinstance(entry, dict):
            raise _invalid(path, f"comment is not an object: {entry!r}")
        comment_path = entry.get("path")
        line = entry.get("line")
        comment_body = entry.get("body")
        if not (
            isinstance(comment_path, str)
            and comment_path
            and isinstance(line, int)
            and not isinstance(line, bool)
            and line > 0
            and isinstance(comment_body, str)
            and comment_body
        ):
            raise _invalid(path, f"comment needs path, line and body: {entry!r}")
        comments.append(ReviewComment(path=comment_path, line=line, body=comment_body))

    if CODE_REVIEW_HEADER not in body:
        body = f"{CODE_REVIEW_HEADER}\n\n{body}"
    return Review(body=body, comments=tuple(comments))


def with_marker(review: Review, marker: str | None) -> Review:
    """Return ``review`` with ``marker`` present exactly once in its body."""
    if not marker or marker in review.body:
        return review
    return replace(review, body=f"{review.body}\n\n{marker}")


def folded_body(review: Review) -> str:
    """The review body with every inline finding appended as a ``path:line`` item.

    GitHub rejects a whole review when one inline anchor is outside the diff.  The retry
    posts the same findings in the body instead, where they remain visible to the gate
    and to the reader.
    """
    if not review.comments:
        return review.body
    items = "\n\n".join(
        f"- `{comment.path}:{comment.line}`: {comment.body}"
        for comment in review.comments
    )
    return f"{review.body}\n\n#### Findings\n\n{items}"


def _has_label(view: dict[str, object], label: str) -> bool:
    labels = view.get("labels")
    return isinstance(labels, list) and any(
        isinstance(entry, dict) and entry.get("name") == label for entry in labels
    )


def publish_review(
    gh: GhClient,
    *,
    owner: str,
    repo: str,
    number: int,
    review_file: Path,
    reviewed_label: str = REVIEWED_LABEL,
    clear_label: str | None = None,
    ensure_marker: str | None = None,
) -> PublishResult:
    """Validate and publish one review file, then update the PR's labels.

    The post is a ``COMMENT`` review on the PR's current head SHA.  If GitHub rejects the
    inline comments (422), the publisher retries once with those comments folded into the
    body.  No other failure is retried: after a timeout the review may already be on the
    PR.  A failed post is a ``review_post_failed`` error and no label is changed.  A label
    failure after a successful post is non-fatal: the review is already on the PR.

    ``clear_label`` is removed after the post when the PR carries it.  ``ready-to-merge``
    is never added, even for a clean review: it approves the merge, and "0 findings" from
    one unattended model is not enough for that.

    ``OSError`` (``gh`` could not be spawned) is handled like any other ``gh`` failure.
    """
    review = with_marker(read_review_file(review_file), ensure_marker)

    try:
        view: object = gh.pr_view(owner=owner, repo=repo, number=number)
    except (RuntimeError, OSError) as e:
        raise ReviewPublishError("review_post_failed", str(e)) from e
    pr = view if isinstance(view, dict) else {}
    head = pr.get("headRefOid")
    if not (isinstance(head, str) and _HEAD_SHA_RE.fullmatch(head)):
        raise ReviewPublishError(
            "review_post_failed", f"PR head SHA unreadable: {head!r}"
        )

    def post(body: str, comments: Sequence[ReviewComment]) -> None:
        gh.pr_review_create(
            owner=owner,
            repo=repo,
            number=number,
            commit_id=head,
            body=body,
            comments=[
                {
                    "path": comment.path,
                    "line": comment.line,
                    "side": "RIGHT",
                    "body": comment.body,
                }
                for comment in comments
            ],
        )

    notes: list[str] = []
    folded = False
    posted_body = review.body
    try:
        post(review.body, review.comments)
    except (RuntimeError, OSError) as e:
        if not review.comments or not isinstance(e, ReviewRejectedError):
            raise ReviewPublishError(
                "review_post_failed", str(e), post_attempted=True
            ) from e
        posted_body = folded_body(review)
        try:
            post(posted_body, ())
        except (RuntimeError, OSError) as retry_error:
            raise ReviewPublishError(
                "review_post_failed", str(retry_error), post_attempted=True
            ) from retry_error
        folded = True
        notes.append(
            f"inline review comments rejected ({e}); posted them in the review body instead"
        )

    label_added = True
    try:
        gh.pr_add_label(owner=owner, repo=repo, number=number, label=reviewed_label)
    except (RuntimeError, OSError) as e:
        label_added = False
        notes.append(f"could not add `{reviewed_label}`: {e}")
    if clear_label is not None and _has_label(pr, clear_label):
        try:
            gh.pr_remove_label(owner=owner, repo=repo, number=number, label=clear_label)
        except (RuntimeError, OSError) as e:
            notes.append(f"could not remove `{clear_label}`: {e}")

    return PublishResult(
        body=posted_body,
        notes=tuple(notes),
        label_added=label_added,
        folded=folded,
    )
