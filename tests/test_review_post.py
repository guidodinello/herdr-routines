"""Tests for the shared review-file publisher (issue 102, adopting 098's contract).

These pin the three acceptance criteria that live entirely in `review_post.py`: a valid
(including clean) review file is read, posted on the PR's head SHA and labelled only after
the post succeeds; a missing/invalid file is rejected with `review_file_invalid` and no
side effects; a failed post fails with `review_post_failed` and changes no label. The
routine-runner integration is pinned in `test_runner.py`.
"""

import json
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import pytest

from herdr_routines.auto_fix import GhClient, PostedBody, ReviewRejectedError

# The publisher is imported lazily inside `_publish` (issue 102 is tests-first): until the
# module exists each test fails on its own with the missing-module error, instead of a
# collection error that would hide every other test in the suite.

# The head SHA the fake `gh pr view` reports: what a post must carry as `commit_id`.
HEAD_SHA = "1e5b0da06400c749e4e1771515a747c54bd6b4e1"
SUMMARY = "Found 0 blocking issue(s) and 0 non-blocking note(s)."


def _as_error(error: str | Exception) -> Exception:
    """A message becomes what `RealGhClient` raises for it: 422 has its own type."""
    if isinstance(error, Exception):
        return error
    return (ReviewRejectedError if "422" in error else RuntimeError)(error)


class FakeGh:
    """GhClient-shaped fake for the publisher: PR view, review post and label add.

    `attempts` records every `pr_review_create` call (successful or rejected); `reviews`
    only the ones that would have landed, in the shape `pr_review_bodies` reads back.
    `events` records the successful mutations in order, which is how "the label is added
    only after the post" is asserted.
    """

    def __init__(
        self,
        *,
        head_sha: object = HEAD_SHA,
        view_error: str | Exception | None = None,
        post_errors: Sequence[str | Exception] = (),
        labels: Sequence[str] = (),
    ) -> None:
        self.labels = list(labels)
        self.labels_removed: list[tuple[int, str]] = []
        self.head_sha = head_sha
        self.view_error = view_error
        self.post_errors = list(post_errors)
        self.viewed: list[int] = []
        self.attempts: list[dict[str, Any]] = []
        self.reviews: list[PostedBody] = []
        self.labels_added: list[tuple[int, str]] = []
        self.events: list[str] = []

    def pr_view(self, *, owner: str, repo: str, number: int) -> dict[str, object]:
        self.viewed.append(number)
        if self.view_error is not None:
            raise _as_error(self.view_error)
        return {
            "headRefOid": self.head_sha,
            "labels": [{"name": name} for name in self.labels],
        }

    def pr_review_create(
        self,
        *,
        owner: str,
        repo: str,
        number: int,
        commit_id: str,
        body: str,
        comments: Sequence[dict[str, object]],
    ) -> None:
        self.attempts.append(
            {
                "number": number,
                "commit_id": commit_id,
                "body": body,
                "comments": [dict(comment) for comment in comments],
            }
        )
        if self.post_errors:
            raise _as_error(self.post_errors.pop(0))
        self.events.append("post")
        self.reviews.append(
            PostedBody(author="tester", body=body, created_at=datetime.now(UTC))
        )

    def pr_remove_label(
        self, *, owner: str, repo: str, number: int, label: str
    ) -> None:
        self.labels_removed.append((number, label))
        self.events.append(f"unlabel:{label}")

    def pr_add_label(self, *, owner: str, repo: str, number: int, label: str) -> None:
        self.labels_added.append((number, label))
        self.events.append(f"label:{label}")


def _publish(gh: FakeGh, review_file: Path, **kwargs: Any) -> Any:
    # Imported here, not at module scope: issue 102 lands tests first, so a missing
    # `review_post` must fail each test on its own rather than break collection for the
    # whole suite. The cast keeps the pre-implementation typecheck green; the publisher's
    # own types check once the module exists.
    from importlib import import_module

    module = cast(Any, import_module("herdr_routines.review_post"))
    return module.publish_review(
        cast(GhClient, gh),
        owner="acme",
        repo="widgets",
        number=7,
        review_file=review_file,
        **kwargs,
    )


def _publish_error(gh: FakeGh, review_file: Path) -> BaseException:
    with pytest.raises(Exception) as excinfo:
        _publish(gh, review_file)
    return excinfo.value


def test_publish_review_posts_clean_review_and_adds_label_after_success(
    tmp_path: Path,
) -> None:
    """AC 1 (issue 102): a clean review (zero findings, no comments) is a real review.

    Code posts it as one COMMENT review on the PR's head SHA with the `### Code review`
    header and the required summary line, and only then adds the `reviewed` label.
    """
    review_file = tmp_path / "clean.review.json"
    # The agent may leave the header out (the skill's step 8 owns it today); the shared
    # validator puts it back, exactly as stage 6's did.
    review_file.write_text(json.dumps({"body": SUMMARY, "comments": []}))
    gh = FakeGh()

    _publish(gh, review_file)

    assert len(gh.attempts) == 1
    posted = gh.attempts[0]
    assert posted["number"] == 7
    assert posted["commit_id"] == HEAD_SHA
    assert posted["comments"] == []
    assert posted["body"].startswith("### Code review")
    assert SUMMARY in posted["body"]
    assert gh.labels_added == [(7, "reviewed")]
    # Order, not just presence: a label before the post is the 12-11 false-reviewed shape.
    assert gh.events == ["post", "label:reviewed"]


def test_publish_review_invalid_or_missing_file_fails_without_side_effects(
    tmp_path: Path,
) -> None:
    """AC 2 (issue 102): the schema is code's, and a bad file posts nothing and labels nothing.

    Every invalid shape the validator rejects gets `review_file_invalid` with the path in
    the detail; a valid file with a configured marker gets that marker in the posted body.
    """
    cases: list[tuple[str, Path]] = [("missing", tmp_path / "missing.review.json")]
    invalid: dict[str, object] = {
        "not-json": "not json {",
        "not-an-object": [],
        "no-body": {"comments": []},
        "body-not-a-string": {"body": 7, "comments": []},
        "no-summary-line": {"body": "Looks good to me.", "comments": []},
        "comments-not-a-list": {"body": SUMMARY, "comments": {}},
        "comment-not-an-object": {"body": SUMMARY, "comments": ["nope"]},
        "comment-without-path": {
            "body": SUMMARY,
            "comments": [{"line": 1, "body": "[blocking] x"}],
        },
        "comment-path-empty": {
            "body": SUMMARY,
            "comments": [{"path": "", "line": 1, "body": "[blocking] x"}],
        },
        "comment-without-line": {
            "body": SUMMARY,
            "comments": [{"path": "src/thing.py", "body": "[blocking] x"}],
        },
        "comment-without-body": {
            "body": SUMMARY,
            "comments": [{"path": "src/thing.py", "line": 1}],
        },
        "comment-line-not-positive": {
            "body": SUMMARY,
            "comments": [{"path": "src/thing.py", "line": 0, "body": "[blocking] x"}],
        },
        "comment-line-negative": {
            "body": SUMMARY,
            "comments": [{"path": "src/thing.py", "line": -3, "body": "[blocking] x"}],
        },
        "comment-line-bool": {
            "body": SUMMARY,
            "comments": [
                {"path": "src/thing.py", "line": True, "body": "[blocking] x"}
            ],
        },
    }
    for name, content in invalid.items():
        path = tmp_path / f"{name}.review.json"
        path.write_text(content if isinstance(content, str) else json.dumps(content))
        cases.append((name, path))
    # A directory reads as an OSError, like a permissions failure but without relying on
    # the test process not being root.
    unreadable = tmp_path / "unreadable.review.json"
    unreadable.mkdir()
    cases.append(("unreadable", unreadable))

    for name, path in cases:
        gh = FakeGh()
        error = _publish_error(gh, path)
        assert getattr(error, "reason", None) == "review_file_invalid", name
        assert str(path) in str(error), name
        assert gh.attempts == [], name
        assert gh.labels_added == [], name

    # The publisher also enforces the routine per-target marker the `review_posted` gate
    # and the `my_open_prs` re-review guard look for, appending it once.
    marker = "<!-- herdr-routines:review job=review-my-prs key=acme/widgets#7 -->"
    finding = {"path": "src/thing.py", "line": 1, "body": "**[blocking]** x"}
    review_file = tmp_path / "marker.review.json"
    review_file.write_text(json.dumps({"body": SUMMARY, "comments": [finding]}))
    gh = FakeGh()

    _publish(gh, review_file, ensure_marker=marker)

    body = gh.attempts[0]["body"]
    assert body.count(marker) == 1
    assert SUMMARY in body
    assert gh.labels_added == [(7, "reviewed")]

    # A marker the agent already wrote is not duplicated.
    already_marked = tmp_path / "already-marked.review.json"
    already_marked.write_text(
        json.dumps({"body": f"{SUMMARY}\n\n{marker}", "comments": []})
    )
    gh = FakeGh()

    _publish(gh, already_marked, ensure_marker=marker)

    assert gh.attempts[0]["body"].count(marker) == 1


def test_publish_review_post_failure_fails_without_label_change(tmp_path: Path) -> None:
    """AC 3 (issue 102): a post that cannot land leaves no review and no `reviewed` label.

    Covers a 422 inline rejection whose folded-body retry also fails, a post failure with
    no comments to fold, and a head SHA the publisher cannot read at all.
    """
    finding = {
        "path": "src/thing.py",
        "line": 1,
        "body": "**[blocking]** `THING` is never read.",
    }
    review_file = tmp_path / "review.review.json"
    review_file.write_text(
        json.dumps(
            {
                "body": f"{SUMMARY}\n\n**[blocking]** `THING` is never read.",
                "comments": [finding],
            }
        )
    )

    # GitHub rejected the inline anchor (the common 422) and the folded retry failed too.
    gh = FakeGh(post_errors=["HTTP 422: line not in diff", "HTTP 422 again"])
    error = _publish_error(gh, review_file)
    assert getattr(error, "reason", None) == "review_post_failed"
    assert len(gh.attempts) == 2
    assert gh.attempts[0]["comments"] == [{**finding, "side": "RIGHT"}]
    # The retry folds the inline findings into the body as `path:line` items.
    assert gh.attempts[1]["comments"] == []
    assert "src/thing.py:1" in gh.attempts[1]["body"]
    assert finding["body"] in gh.attempts[1]["body"]
    assert gh.reviews == []
    assert gh.labels_added == []

    # No inline comment to fold: a single failed post is a failed run, not a retry.
    clean = tmp_path / "clean.review.json"
    clean.write_text(json.dumps({"body": SUMMARY, "comments": []}))
    gh = FakeGh(post_errors=["gh api pulls/7/reviews failed: HTTP 502"])
    error = _publish_error(gh, clean)
    assert getattr(error, "reason", None) == "review_post_failed"
    assert len(gh.attempts) == 1
    assert gh.reviews == []
    assert gh.labels_added == []

    # The PR head SHA cannot be read: nothing is posted at all.
    for label, gh in (
        ("pr view fails", FakeGh(view_error="gh pr view 7 failed")),
        ("head sha unreadable", FakeGh(head_sha=None)),
    ):
        error = _publish_error(gh, review_file)
        assert getattr(error, "reason", None) == "review_post_failed", label
        assert gh.attempts == [], label
        assert gh.labels_added == [], label


def _write_review_with_finding(tmp_path: Path) -> Path:
    path = tmp_path / "finding.review.json"
    finding = {"path": "src/thing.py", "line": 1, "body": "**[blocking]** x"}
    path.write_text(json.dumps({"body": SUMMARY, "comments": [finding]}))
    return path


@pytest.mark.parametrize(
    "error",
    [
        pytest.param("gh api pulls/7/reviews failed: gh timed out", id="timeout"),
        pytest.param("gh api pulls/7/reviews failed: HTTP 502", id="server-error"),
        pytest.param(FileNotFoundError("gh"), id="gh-not-spawned"),
    ],
)
def test_a_post_github_did_not_reject_is_never_sent_twice(
    tmp_path: Path, error: str | Exception
) -> None:
    """Only a 422 proves nothing landed; after a timeout a retry could post twice."""
    gh = FakeGh(post_errors=[error])

    raised = _publish_error(gh, _write_review_with_finding(tmp_path))

    assert getattr(raised, "reason", None) == "review_post_failed"
    assert getattr(raised, "post_attempted", None) is True
    assert len(gh.attempts) == 1
    assert gh.labels_added == []


@pytest.mark.parametrize(
    "gh",
    [
        pytest.param(FakeGh(view_error="gh pr view 7 failed"), id="view-fails"),
        pytest.param(FakeGh(view_error=FileNotFoundError("gh")), id="gh-not-spawned"),
        pytest.param(FakeGh(head_sha=None), id="head-unreadable"),
    ],
)
def test_a_failure_before_the_post_says_nothing_was_attempted(
    tmp_path: Path, gh: FakeGh
) -> None:
    raised = _publish_error(gh, _write_review_with_finding(tmp_path))

    assert getattr(raised, "reason", None) == "review_post_failed"
    assert getattr(raised, "post_attempted", None) is False
    assert gh.attempts == []


def test_clear_label_is_removed_after_the_post_only_when_the_pr_has_it(
    tmp_path: Path,
) -> None:
    review_file = _write_review_with_finding(tmp_path)

    gh = FakeGh(labels=["bug", "pending-review"])
    _publish(gh, review_file, clear_label="pending-review")
    assert gh.events == ["post", "label:reviewed", "unlabel:pending-review"]

    gh = FakeGh(labels=["bug"])
    _publish(gh, review_file, clear_label="pending-review")
    assert gh.labels_removed == []

    gh = FakeGh(labels=["pending-review"], post_errors=["HTTP 502"])
    with pytest.raises(RuntimeError):
        _publish(gh, review_file, clear_label="pending-review")
    assert gh.labels_removed == []
