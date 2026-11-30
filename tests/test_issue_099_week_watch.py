"""Doc guards for issue 099's week-long `agent_prompt_stalled` watch.

099 is an operational watch, not an offline code feature. The offline-provable
half (the readiness gate) landed in run 20261128T050000Z; what remains is a week
of scheduled runs on the Pi, which no worktree can inspect. This run's job is to
record in 099's `## Log`: the offline readiness-fix hand-off, the repeatable
Pi-side check, the evidence entry contract, the clean-week closing rule and the
narrow recurrence rule — and to say that production confirmation is still
pending.

The pipeline's bookkeeping flips a picked issue to `status: done` before the PR
opens, so these tests read the working tree and assert the issue is still
`open`. A `done` flip is bookkeeping, not a week of evidence; a closing entry
with the evidence is the only thing allowed to close the watch.
"""

from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
ISSUES_DIR = REPO_ROOT / "docs" / "process" / "issues"
ISSUE_092 = ISSUES_DIR / "092-opencode2-prompt-stalled-after-start.md"
ISSUE_099 = ISSUES_DIR / "099-opencode2-prompt-stall-week-watch.md"
ROADMAP = REPO_ROOT / "ROADMAP.md"

# The date the offline-fix hand-off entry is recorded under.
WATCH_DATE = "2026-11-30"

# A `## Log` entry starts with a bolded date at column 0, e.g.
# `- **2026-11-30**: ...`; continuation lines are indented.
_ENTRY_START = re.compile(r"(?m)^- \*\*")


def _frontmatter(text: str) -> str:
    assert text.startswith("---\n"), "document has no frontmatter"
    return text.split("---", 2)[1]


def _log_section(text: str) -> str:
    assert "## Log" in text, "issue has no `## Log` section"
    return text.split("## Log", 1)[1]


def _after_watch_heading(text: str) -> str:
    """Text from the `2026-11-30` entry marker to the end of the issue."""
    match = re.search(rf"(?m)^- \*\*{WATCH_DATE}\*\*", _log_section(text))
    assert match is not None, (
        f"issue 099's `## Log` has no {WATCH_DATE} entry recording this run"
    )
    return _log_section(text)[match.end() :]


def _watch_entry(text: str) -> str:
    """The `2026-11-30` entry, up to the next bolded log entry."""
    rest = _after_watch_heading(text)
    nxt = _ENTRY_START.search(rest)
    return rest[: nxt.start()] if nxt else rest


def _issue_099_text() -> str:
    assert ISSUE_099.is_file(), f"missing issue file: {ISSUE_099}"
    return ISSUE_099.read_text()


def _watch_log() -> tuple[str, str]:
    text = _issue_099_text()
    return text, _watch_entry(text)


def _assert_issue_stays_open(text: str) -> None:
    frontmatter = _frontmatter(text)
    assert re.search(r"(?m)^status: open$", frontmatter), (
        "099 must stay `status: open`: this run has no week of Pi-side evidence, "
        f"so a `done` flip is bookkeeping only\n{frontmatter}"
    )


def _assert_no_closing_entry(text: str) -> None:
    """No entry may be appended after the hand-off: closing needs the evidence."""
    assert _ENTRY_START.search(_after_watch_heading(text)) is None, (
        f"a log entry was appended after the {WATCH_DATE} hand-off; closing "
        "evidence requires a week of scheduled Pi-side runs, which this run "
        "did not collect"
    )


def _assert_mentions(entry: str, *patterns: str) -> None:
    missing = [p for p in patterns if re.search(p, entry, re.IGNORECASE) is None]
    assert not missing, (
        f"the {WATCH_DATE} entry is missing required wording {missing}; "
        f"entry was:\n{entry}"
    )


# ---------------------------------------------------------------------------
# Blocking criteria 1-5: the hand-off, the check, the contract, the rules.
# ---------------------------------------------------------------------------


def test_issue_099_log_records_offline_fix_and_pending_week_watch() -> None:
    """Criterion 1: 099 gains a 2026-11-30 entry that records the offline
    readiness-fix hand-off, says week-long production confirmation is still
    pending on the Pi, carries no closing evidence, and leaves the issue
    `status: open`."""
    text, entry = _watch_log()

    _assert_issue_stays_open(text)
    _assert_no_closing_entry(text)

    # The offline readiness fix and its hand-off are named.
    _assert_mentions(entry, r"\boffline\b", r"\bhand-?off\b|\bhanded\b")
    _assert_mentions(entry, r"interactive_ready|\breadiness\b")
    # The production confirmation is explicitly still pending, on the Pi.
    _assert_mentions(entry, r"\bpending\b", r"\bweek\b", r"\bpi\b")


def test_issue_099_log_pins_the_pi_check_procedure() -> None:
    """Criterion 2: the entry pins the repeatable Pi-side check — scan
    `history.jsonl` and `herdr-routines.log*` for `agent_prompt_stalled` since
    the previous check, focus on runs whose first prompt follows an opencode
    start, and record timestamp, run/job, agent kind/model, excerpt and retry
    absorption for each hit."""
    _text, entry = _watch_log()

    _assert_mentions(
        entry,
        r"history\.jsonl",
        r"herdr-routines\.log",
        r"agent_prompt_stalled",
        r"since (?:the )?(?:previous|last|prior) check",
    )
    _assert_mentions(entry, r"first prompt", r"opencode", r"\bstart")

    # What each hit must record.
    _assert_mentions(
        entry,
        r"\btimestamp\b",
        r"\brun\b",
        r"\bjob\b",
        r"\bkind\b",
        r"\bmodel\b",
        r"\bexcerpt\b",
        r"\bretry\b",
        r"\babsorb",
    )


def test_issue_099_log_defines_the_evidence_entry_contract() -> None:
    """Criterion 3: the entry defines the log contract — date, evidence
    source(s), window covered, whether any `agent_prompt_stalled` occurred on
    an opencode start, and whether a retry absorbed any, including runs that
    ended `done`."""
    _text, entry = _watch_log()

    _assert_mentions(entry, r"\bdate\b", r"evidence source|\bsources?\b")
    _assert_mentions(entry, r"\bwindow\b")
    _assert_mentions(entry, r"agent_prompt_stalled", r"opencode", r"\bstart")
    _assert_mentions(entry, r"\bretry\b", r"\babsorb")
    _assert_mentions(entry, r"\bdone\b")


def test_issue_099_closing_rule_requires_a_clean_week() -> None:
    """Criterion 4: closing needs a week of scheduled runs with no such
    occurrence plus a closing entry carrying the evidence. This run neither
    flips 099 to `done` nor writes closing evidence, and calls the pipeline's
    bookkeeping flip bookkeeping."""
    text, entry = _watch_log()

    _assert_mentions(entry, r"\bweek\b", r"scheduled runs")
    _assert_mentions(entry, r"\bclos", r"\bevidence\b")
    # The bookkeeping flip is named for what it is: not evidence.
    _assert_mentions(entry, r"\bbookkeeping\b")

    _assert_issue_stays_open(text)
    _assert_no_closing_entry(text)


def test_issue_099_recurrence_response_stays_narrow() -> None:
    """Criterion 5: a recurrence records timestamp, run/job, agent kind/model,
    excerpt and retry absorption, then applies only the smallest
    evidence-matching fix with a regression test proving no double-prompt on
    ambiguous delivery. Retries are never broadened to settle timeouts, wrapper
    timeouts (exit 124), exit-0 shape errors, or unknown delivery."""
    _text, entry = _watch_log()

    # The recurrence record repeats the per-hit fields ...
    _assert_mentions(
        entry,
        r"\btimestamp\b",
        r"\brun\b",
        r"\bjob\b",
        r"\bkind\b",
        r"\bmodel\b",
        r"\bexcerpt\b",
        r"\babsorb",
    )
    # ... then the smallest evidence-matching fix, with its regression test.
    _assert_mentions(entry, r"\bsmallest\b", r"\bfix\b", r"regression test")
    _assert_mentions(entry, r"double[-\s]?prompt", r"\bambiguous\b")
    # The whitelist boundary is named, not just "do not broaden retries".
    _assert_mentions(entry, r"\bsettle\b", r"\btimeout")
    _assert_mentions(entry, r"\b124\b")
    _assert_mentions(entry, r"exit[-\s]?0", r"\bshape\b")
    _assert_mentions(entry, r"unknown delivery")
    _assert_mentions(entry, r"(?:never|not)\s+broaden\w*")


# ---------------------------------------------------------------------------
# Non-blocking criterion 8: ROADMAP adjacency.
# ---------------------------------------------------------------------------


_ISSUE_LINK_RE = re.compile(r"docs/process/issues/(\d{3})-[\w-]+\.md")

# Frontmatter values that must not be restated in ROADMAP prose.
_STATUS_TOKENS = ("open", "in-progress", "done", "blocked")
_PRIORITY_TOKENS = ("high", "medium", "low")
_FORBIDDEN_RE = re.compile(
    "|".join(
        [rf"`{re.escape(t)}`" for t in (*_STATUS_TOKENS, *_PRIORITY_TOKENS)]
        + [r"\bstatus:"]
    )
)
_BOLD_TITLE_RE = re.compile(r"\*\*.*?\*\*")


def _roadmap_entries(text: str) -> list[str]:
    """Bullets and paragraphs, continuation lines folded in (same shape as
    ``tests/test_roadmap_index.py``'s parser)."""
    entries: list[str] = []
    current: list[str] = []
    for line in text.splitlines():
        starts_new = line.startswith(("- ", "#")) or not line.strip()
        if starts_new and current:
            entries.append(" ".join(current))
            current = []
        if line.strip() and not line.startswith("#"):
            current.append(line.strip())
    if current:
        entries.append(" ".join(current))
    return entries


def test_roadmap_keeps_099_directly_after_092() -> None:
    """Criterion 8: `ROADMAP.md` keeps the 099 bullet immediately after the 092
    bullet, both issue files remain linked, and neither entry restates its
    status in prose."""
    assert ISSUE_092.is_file(), f"missing issue file: {ISSUE_092}"
    assert ISSUE_099.is_file(), f"missing issue file: {ISSUE_099}"

    entries = _roadmap_entries(ROADMAP.read_text())
    positions_092 = [i for i, entry in enumerate(entries) if ISSUE_092.name in entry]
    positions_099 = [i for i, entry in enumerate(entries) if ISSUE_099.name in entry]

    assert len(positions_092) == 1, (
        f"ROADMAP.md must link {ISSUE_092.name} exactly once, found at {positions_092}"
    )
    assert len(positions_099) == 1, (
        f"ROADMAP.md must link {ISSUE_099.name} exactly once, found at {positions_099}"
    )
    assert positions_099[0] == positions_092[0] + 1, (
        "the 099 bullet must sit immediately after the 092 bullet; "
        f"092 is entry {positions_092[0]}, 099 is entry {positions_099[0]}"
    )

    for position in (positions_092[0], positions_099[0]):
        entry = entries[position]
        hits = _FORBIDDEN_RE.findall(_BOLD_TITLE_RE.sub("", entry))
        assert not hits, (
            "ROADMAP.md restates status/priority that lives in the issue file's "
            f"frontmatter: {sorted(set(hits))} in {entry[:80]!r}"
        )
