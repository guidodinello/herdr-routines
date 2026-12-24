"""A pipeline run's state: the `state.json` in its worktree and the report that marks its end.

The only module that reads or writes a run's `state.json` and its keys, and the one that says
where the two files are and when a run is over. Other modules may name them in messages.
It knows files only: it never imports the herdr client, so `gc` and `pick_feature` can use it.

- A run is over when its report exists. Who closes a dead run is not decided here: that is
  the tick and the watchdog.
- The stage recorded in the file is the last one that passed its gate, which is where a
  resume starts. The stage that is running is in the agent's name (issue 068):
  `stage_from_agent_name`.
- The tick, the watchdog and the pipeline can run from checkouts of different age. Keys,
  their types and the report's wording are a format on disk: add, never rename.
"""

import json
import os
import re
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path

from logger import get_logger

from herdr_routines.history import default_reports_dir
from herdr_routines.pipeline_stages import STAGES

log = get_logger(__name__)

_STATE_FILE = "state.json"
_WORKTREE_PREFIX = "auto-pipeline-"
_BRANCH_PREFIX = "auto/pipeline-"

# Real opencode session ids are `ses_` + 20+ alphanumerics, all distinct across stages
# (each stage is its own fresh session — design.md G-17). Anything shorter, containing a
# separator, matching a placeholder word, or duplicated means the per-stage session independence
# contract was faked (observed: `ses_..._fake1`, `ses_fake_1_<run_id>` — 2026-09-06/07).
_SESSION_ID_RE = re.compile(r"^ses_[A-Za-z0-9]{20,}$")
_FABRICATED_MARKERS = (
    "fake",
    "placeholder",
    "dummy",
    "stub",
    "todo",
    "example",
    "sample",
    "mock",
)

_OUTCOME_RE = re.compile(r"^##\s*Outcome:\s*(?P<status>.+?)\s*$", re.MULTILINE)


# -- where things are --------------------------------------------------------------


def default_worktrees_root() -> Path:
    """Where `herdr worktree create` puts the runs' worktrees on this host.

    herdr-routines' own, whatever repo is being looked at: pipeline runs exist only for it.
    Not for sweeping another repo's worktrees — a scan rooted here, compared against that
    repo's registrations, reported every entry, a live one included, as an orphan (issue
    048)."""
    return Path.home() / ".herdr" / "worktrees" / "herdr-routines"


def pipeline_branch(run_id: str) -> str:
    """`auto/pipeline-<run_id>`."""
    return f"{_BRANCH_PREFIX}{run_id}"


def run_id_from_branch(branch: str) -> str | None:
    """The run id in a pipeline branch's name, None for any other branch. Test with
    `is None`: a bare `auto/pipeline-` gives an empty id."""
    if not branch.startswith(_BRANCH_PREFIX):
        return None
    return branch.removeprefix(_BRANCH_PREFIX)


def state_path(worktrees_root: Path, run_id: str) -> Path | None:
    """The run's state file, or None. Tries the id as given, then lowercased: herdr
    lowercases the branch into the directory name."""
    for candidate in (
        worktrees_root / f"{_WORKTREE_PREFIX}{run_id}" / _STATE_FILE,
        worktrees_root / f"{_WORKTREE_PREFIX}{run_id.lower()}" / _STATE_FILE,
    ):
        if candidate.exists():
            return candidate
    return None


def report_path(reports_dir: Path, run_id: str) -> Path:
    """Where a run's report is written: `pipeline-<run_id>.md`."""
    return reports_dir / f"pipeline-{run_id}.md"


def agent_name(stage: int, run_id: str) -> str:
    """`pl-<N>-<run_id>`, lowercased, as herdr registers it.

    Lowercased because `herdr` lowercases the branch into the worktree directory name, and
    the agent name has to match what `agent_session_id` is later asked about — an agent
    started under one casing is not found under the other on every host whose filesystem
    folded it."""
    return f"pl-{stage}-{run_id}".lower()


def stage_from_agent_name(name: str, run_id: str) -> int | None:
    """The stage that is running, from its agent's name; None if it is not this run's."""
    prefix = "pl-"
    suffix = f"-{run_id}".lower()
    lowered = name.lower()
    if not (lowered.startswith(prefix) and lowered.endswith(suffix)):
        return None
    middle = lowered[len(prefix) : -len(suffix)]
    return int(middle) if middle.isdigit() else None


def agents_of_run[Entry](agents: Mapping[str, Entry], run_id: str) -> dict[str, Entry]:
    """The entries of `agents`, keyed by agent name, that are this run's stage agents. No
    `rt-<job>` routine agent is one, so closing these never sweeps one up."""
    return {
        name: entry
        for name, entry in agents.items()
        if stage_from_agent_name(name, run_id) is not None
    }


# -- the keys ----------------------------------------------------------------------


def _str(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _int(value: object) -> int | None:
    # bool is an int subclass; `True` as a stage number is a bug, not a 1.
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return None


def _artifact(document: Mapping[str, object], key: str) -> str | None:
    artifacts = document.get("artifact_paths")
    return _str(artifacts.get(key)) if isinstance(artifacts, dict) else None


def _issue_id(feature_source: str | None) -> str | None:
    """The `NNN` in `docs/process/issues/056-<slug>.md`, or None.

    Read from the recorded `feature_source` rather than a new flag, so stage 5 cannot be
    pointed at a different issue than the one prepare picked — and so its
    `git show HEAD:<path>` flip check checks the same file the flip rewrites."""
    if not feature_source:
        return None
    match = re.match(r"^(\d+)", Path(feature_source).name)
    return match.group(1) if match else None


def _sessions_issue(document: Mapping[str, object]) -> str | None:
    """Reason string if the document's `stage_sessions` shows the G-17 layout contract was
    not honored; None if it looks genuine.

    A legitimate run records one real session id per stage that ran an agent. Two stages
    legitimately share: stage 5 runs no agent (no session id), and stage 7 resumes stage
    4's session on purpose — both are declared in `STAGES` rather than special-cased here,
    so `pipeline_run` (which writes the ids) and this gate (which audits them) read the
    same table and cannot disagree. Everything else — a reused session across independent
    stages, a placeholder id, a stage that never recorded one — is unprovable independence,
    and "unverifiable" is treated as "failed" here on purpose."""
    sessions = document.get("stage_sessions")
    if not isinstance(sessions, dict) or not sessions:
        return "stage_sessions is missing or empty"
    values = [v for v in sessions.values() if isinstance(v, str)]
    if len(values) != len(sessions):
        return "stage_sessions has non-string entries"
    for value in values:
        low = value.lower()
        if any(marker in low for marker in _FABRICATED_MARKERS):
            return f"stage_sessions contains a placeholder id ({value!r})"
    for value in values:
        if not _SESSION_ID_RE.match(value):
            return f"stage_sessions entry is not a real session id ({value!r})"

    # Reuse is legal only where STAGES says it is: stage 7 reuses stage 4's id. Any other
    # repetition means two independent stages shared one conversation.
    reuse_allowed: dict[str, str] = {
        str(spec.reuses_stage): str(spec.stage)
        for spec in STAGES
        if spec.reuses_stage is not None
    }
    seen: dict[str, str] = {}
    for key, value in sessions.items():
        owner = seen.get(value)
        if owner is None:
            seen[value] = str(key)
            continue
        if reuse_allowed.get(owner) != str(key):
            return (
                f"stage_sessions reuses one session across stages {owner} and {key} "
                f"(stages not independent)"
            )

    current_stage = _int(document.get("current_stage"))
    if current_stage is not None:
        reached = min(current_stage, len(STAGES))
        # Every independent stage that ran an agent must have recorded *its own* id,
        # keyed by its stage number. A count would let a key that maps to no stage pad
        # over a stage that recorded nothing. Stage 5 (no model) records none, and a
        # reused stage shares its owner's id, so neither is required to have a key.
        missing = [
            spec.stage
            for spec in STAGES[:reached]
            if spec.model is not None
            and spec.reuses_stage is None
            and str(spec.stage) not in sessions
        ]
        if missing:
            return (
                f"stage_sessions has no session for stage(s) "
                f"{', '.join(map(str, missing))} but the run reached stage "
                f"{current_stage} — {len(missing)} stage(s) unverified"
            )
    return None


# -- looking at a run from outside -------------------------------------------------


@dataclass(frozen=True, slots=True)
class PipelineRun:
    """What a state file says about a run. A key that is missing or has the wrong type is
    None (`""` for `run_id`): thin and old files are normal."""

    state_path: Path
    run_id: str
    branch: str = ""  # the recorded one, else derived from run_id
    issue_id: str | None = None  # the NNN of the issue it builds
    deadline_epoch: int | None = None  # what the file says; see the watchdog
    passed_stage: int | None = None  # the last stage that passed its gate
    recorded_report: Path | None = None
    repo_parent: Path | None = None
    resume_count: int = 0
    sessions_issue: str | None = None  # why the stages were not independent (G-17)


def _document(path: Path) -> dict[str, object]:
    """The file's JSON object. Raises OSError, ValueError (broken JSON and invalid UTF-8
    included) or TypeError."""
    document = json.loads(path.read_text())
    if not isinstance(document, dict):
        raise TypeError(f"state.json is not a JSON object: {path}")
    return document


def read_run(path: Path) -> PipelineRun | None:
    """The run in this state file. None, with a logged warning, when it cannot be read or
    is not a JSON object (broken JSON and invalid UTF-8 included). None means "cannot
    tell"."""
    try:
        document = _document(path)
    except (OSError, ValueError) as e:
        log.warning("skipping unreadable %s: %s", path, e)
        return None
    except TypeError:
        log.warning("skipping %s: top level is not an object", path)
        return None
    run_id = _str(document.get("run_id")) or ""
    report = _artifact(document, "report")
    repo_parent = _str(document.get("repo_parent"))
    return PipelineRun(
        state_path=path,
        run_id=run_id,
        branch=_str(document.get("branch"))
        or (pipeline_branch(run_id) if run_id else ""),
        issue_id=_issue_id(_str(document.get("feature_source"))),
        deadline_epoch=_int(document.get("deadline_epoch")),
        passed_stage=_int(document.get("current_stage")),
        recorded_report=Path(report) if report else None,
        repo_parent=Path(repo_parent) if repo_parent else None,
        resume_count=_int(document.get("resume_count")) or 0,
        sessions_issue=_sessions_issue(document),
    )


def _report_paths(reports_dir: Path, run_id: str, recorded: Path | None) -> list[Path]:
    """Every path where a report counts as this run's. The recorded one is authoritative,
    but the repo's own docs disagree on the mirrored convention between `<run_id>.md`
    (`orchestrator-prompt.md`, `design.md`) and `pipeline-<run_id>.md` (`design.md`'s real
    example) — check both rather than pick one and risk reporting on a run that already
    finished cleanly."""
    paths = [report_path(reports_dir, run_id), reports_dir / f"{run_id}.md"]
    if recorded is not None:
        paths.append(recorded)
    return paths


def _is_written(path: Path) -> bool:
    """Whether `path` holds a report. A blank file is not one: the tick does not close a
    run on it, and the launcher's stub is blank for the instant it is being written. A
    file that is there and cannot be read counts as one, or the watchdog could resume a
    run that had finished."""
    try:
        return bool(path.read_text().strip())
    except FileNotFoundError:
        return False
    except OSError, ValueError:
        log.warning("counting %s as a report: it cannot be read", path, exc_info=True)
        return True


def _has_report(reports_dir: Path, run: PipelineRun) -> bool:
    paths = _report_paths(reports_dir, run.run_id, run.recorded_report)
    return any(_is_written(p) for p in paths)


def runs_in_flight(
    worktrees_root: Path | None = None, reports_dir: Path | None = None
) -> list[PipelineRun]:
    """Every run with a run id and no report, each once, sorted by path. A directory
    argument left out means this host's own. A run without a deadline is included. In
    flight does not mean alive.

    A file that cannot be read counts as no run, with a logged warning. Writes are atomic,
    so only a damaged disk leads there, and holding back every claim or branch because of
    one bad file would be worse. A second path to a file already read (herdr can leave a
    link next to the real worktree, issue 045) is skipped, so no run is handled twice."""
    root = default_worktrees_root() if worktrees_root is None else worktrees_root
    reports = default_reports_dir() if reports_dir is None else reports_dir
    if not root.exists():
        return []
    runs = []
    seen: set[Path] = set()
    for path in sorted(root.glob(f"{_WORKTREE_PREFIX}*/{_STATE_FILE}")):
        target = path.resolve()
        if target in seen:
            continue
        seen.add(target)
        run = read_run(path)
        if run is None:
            continue
        if not run.run_id:
            log.warning("skipping %s: missing run_id", path)
            continue
        if not _has_report(reports, run):
            runs.append(run)
    return runs


def branch_in_flight(branch: str) -> bool:
    """Whether a run in flight on this host builds this branch. Reads no file for a branch
    that is not a pipeline's. A state file that cannot be read counts as no run, for the
    reason in `runs_in_flight`."""
    if run_id_from_branch(branch) is None:
        return False
    return any(run.branch == branch for run in runs_in_flight())


def run_ids_with_state(worktrees_root: Path) -> set[str]:
    """Lowercased run ids of every run whose worktree holds a `state.json`, finished or
    not; the file is not parsed. `iterdir`/`stat` rather than `glob`/`exists`, which can
    swallow permission errors: a caller that deletes files must not read "can't look" as
    "no runs"."""
    try:
        worktrees = list(worktrees_root.iterdir())
    except FileNotFoundError:
        return set()
    run_ids = set()
    for worktree in worktrees:
        if not worktree.name.startswith(_WORKTREE_PREFIX):
            continue
        try:
            (worktree / _STATE_FILE).stat()
        except FileNotFoundError, NotADirectoryError:
            continue
        run_ids.add(worktree.name.removeprefix(_WORKTREE_PREFIX).lower())
    return run_ids


# -- writing it --------------------------------------------------------------------


def _atomic_write_text(path: Path, text: str) -> None:
    """Tmpfile in the *same directory* (so `os.replace` is a same-filesystem rename, not a
    copy), then the rename. A reader therefore never observes a partially written file
    (G-9), and a failure part-way leaves no file at `path` at all. Shared by the state
    file and the report, so the two files tick reads cannot drift apart on atomicity."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=path.parent, prefix=f".{path.name}.", suffix=".tmp"
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w") as handle:
            handle.write(text)
        os.replace(tmp_path, path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def _write_document(path: Path, document: Mapping[str, object]) -> None:
    _atomic_write_text(path, json.dumps(document, indent=2, sort_keys=True) + "\n")


def _drop_earlier_reports(paths: list[Path]) -> None:
    """A report that is there before the run starts cannot be this run's: left in place,
    the run reads as over while it is live, and `babysit-prs` can send a fix worker to its
    branch. Raises OSError."""
    for path in paths:
        if not path.exists():
            continue
        try:
            outcome = report_outcome(path.read_text())
        except OSError, ValueError:
            outcome = None
        path.unlink(missing_ok=True)
        log.warning(
            "removed a report left by an earlier attempt: %s (outcome: %s)",
            path,
            outcome,
        )


def create_state(
    worktree: Path,
    *,
    run_id: str,
    branch: str,
    shared_workspace: str,
    deadline_epoch: int,
    repo_parent: Path,
    issue_source: str,
    report: Path,
    reports_dir: Path | None = None,
) -> Path:
    """Write a new run's state file and return its path. First removes any report already
    at a path that would end this run (`reports_dir` left out means this host's own).
    Raises OSError; then no state file is written."""
    reports = default_reports_dir() if reports_dir is None else reports_dir
    _drop_earlier_reports(_report_paths(reports, run_id, report))
    path = worktree / _STATE_FILE
    _write_document(
        path,
        {
            "run_id": run_id,
            "current_stage": 0,
            "pr_number": None,
            "shared_worktree": str(worktree),
            "branch": branch,
            "shared_workspace": shared_workspace,
            "deadline_epoch": deadline_epoch,
            "repo_parent": str(repo_parent),
            # Starts at zero so the watchdog's single-attempt cap has a counter to move; a
            # state file without it is from before resume existed and is simply not
            # resumed (it lacks `repo_parent` too).
            "resume_count": 0,
            "feature_source": issue_source,
            "artifact_paths": {
                "spec": str(
                    worktree / "docs" / "pipeline" / "runs" / run_id / "spec.md"
                ),
                "report": str(report),
            },
            "stage_sessions": {},
        },
    )
    return path


def record_resume(
    path: Path, *, deadline_epoch: int, resume_count: int, at: datetime
) -> None:
    """Record a resume: re-reads the file and changes these three facts only. Raises
    OSError, ValueError or TypeError."""
    document = _document(path)
    document["deadline_epoch"] = deadline_epoch
    document["resume_count"] = resume_count
    document["resumed_at"] = at.isoformat()
    _write_document(path, document)


@dataclass(frozen=True, slots=True)
class RunState:
    """The state as the stage loop sees it: the only view that can advance a run.
    Immutable: every change writes the file atomically and returns the new state. Keys it
    does not know are kept."""

    path: Path
    run_id: str
    worktree: Path
    branch: str
    spec: Path
    issue_source: str | None
    deadline_epoch: int | None
    shared_workspace: str | None
    current_stage: int
    pr_number: int | None
    _sessions: dict[str, str]
    # The worktree HEAD recorded before stages 3 and 4 started, keyed by stage number.
    # Write-once (see `record_base`): the "test author touched only tests/" and "the
    # implementer removed no named test" checks diff against these.
    _bases: dict[str, str]
    # The document as it was read, kept so writing it back cannot silently drop a key
    # this class does not know about. See `_payload`.
    _raw: dict[str, object] = field(default_factory=dict)

    @classmethod
    def read(cls, path: Path) -> RunState:
        """Raises OSError, ValueError or TypeError when unreadable, or when the spec,
        worktree or branch is missing."""
        document = _document(path)
        spec = _artifact(document, "spec")
        worktree = _str(document.get("shared_worktree"))
        branch = _str(document.get("branch"))
        if spec is None or worktree is None or branch is None:
            raise ValueError(
                "state.json is missing one of artifact_paths.spec, shared_worktree, "
                "branch — all three are written by pipeline-prepare"
            )
        sessions = document.get("stage_sessions")
        bases = document.get("stage_bases")
        return cls(
            path=path,
            run_id=_str(document.get("run_id")) or "",
            worktree=Path(worktree),
            branch=branch,
            spec=Path(spec),
            issue_source=_str(document.get("feature_source")),
            deadline_epoch=_int(document.get("deadline_epoch")),
            shared_workspace=_str(document.get("shared_workspace")),
            current_stage=_int(document.get("current_stage")) or 0,
            pr_number=_int(document.get("pr_number")),
            _sessions=(
                {str(k): v for k, v in sessions.items() if isinstance(v, str)}
                if isinstance(sessions, dict)
                else {}
            ),
            _bases=(
                {str(k): v for k, v in bases.items() if isinstance(v, str)}
                if isinstance(bases, dict)
                else {}
            ),
            _raw=document,
        )

    @property
    def issue_id(self) -> str | None:
        """The NNN of the issue the run builds, or None."""
        return _issue_id(self.issue_source)

    def session(self, stage: int) -> str | None:
        """The session id recorded for `stage`."""
        return self._sessions.get(str(stage))

    def base(self, stage: int) -> str | None:
        """The commit `stage` started from, as recorded."""
        return self._bases.get(str(stage))

    def sessions_issue(self) -> str | None:
        """Same check as `PipelineRun.sessions_issue`, on what would be written."""
        return _sessions_issue(self._payload())

    def record_session(self, stage: int, session_id: str) -> RunState:
        """Record the session id of the agent that ran `stage`."""
        return self._commit(
            replace(self, _sessions={**self._sessions, str(stage): session_id})
        )

    def record_base(self, stage: int, commit: str) -> RunState:
        """Write-once: a stage that already has a base keeps it, and nothing is written."""
        if str(stage) in self._bases:
            return self
        return self._commit(replace(self, _bases={**self._bases, str(stage): commit}))

    def record_pr(self, number: int) -> RunState:
        """Record the run's pull request."""
        return self._commit(replace(self, pr_number=number))

    def pass_stage(self, stage: int) -> RunState:
        """Move the resume point. Call only after the stage's gate passed."""
        return self._commit(replace(self, current_stage=stage))

    def _commit(self, updated: RunState) -> RunState:
        _write_document(updated.path, updated._payload())
        return updated

    def _payload(self) -> dict[str, object]:
        """The full document to write back: the file as read, with these fields replaced
        on top.

        Start from the parsed document rather than from a literal, because the write
        replaces the file wholesale — a payload built only from the fields listed here
        would erase everything else on the first change. Two concrete casualties of that,
        both load-bearing elsewhere: `artifact_paths.report` (tells a finished run from a
        stalled one) and any key a future pre-flight adds. Preserving the document rather
        than widening this dataclass means neither can be lost by forgetting to add a
        field here."""
        document = dict(self._raw)
        existing = document.get("artifact_paths")
        artifacts = dict(existing) if isinstance(existing, dict) else {}
        artifacts["spec"] = str(self.spec)
        document.update(
            {
                "run_id": self.run_id,
                "current_stage": self.current_stage,
                "pr_number": self.pr_number,
                "shared_worktree": str(self.worktree),
                "branch": self.branch,
                "shared_workspace": self.shared_workspace,
                "deadline_epoch": self.deadline_epoch,
                "feature_source": self.issue_source,
                "artifact_paths": artifacts,
                "stage_sessions": dict(self._sessions),
                "stage_bases": dict(self._bases),
            }
        )
        return document


# -- the report --------------------------------------------------------------------


def write_report(
    path: Path, *, run_id: str, outcome: str, lines: list[str], title: str
) -> None:
    """Atomically write the report that ends a run. `## Outcome: <outcome>` follows the
    title: the "near the top, trivial to `grep -m1`" rule the orchestrator prompt
    documents. A torn write would read as `outcome_marker_missing`, and, being non-empty,
    would also defeat the launcher's `[ ! -s "$REPORT" ]` backstop.

    `title` names the writer: several failure sources write to the same file path, and a
    report that names the wrong one is the first thing a human reads at 5am."""
    body = [
        f"# Pipeline run {run_id} — {title}",
        "",
        f"## Outcome: {outcome}",
        "",
        *lines,
        "",
    ]
    _atomic_write_text(path, "\n".join(body))


def report_outcome(text: str) -> str | None:
    """What a report's first `## Outcome:` line says, None when it has none."""
    match = _OUTCOME_RE.search(text)
    return match.group("status") if match else None
