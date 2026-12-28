"""Where each state file lives, and that one module holds the rule (issue 120).

The expected paths are spelled out here, not built with the function under test.
"""

import ast
from collections.abc import Callable
from pathlib import Path

import pytest

import herdr_routines
from herdr_routines.claims import default_claims_path
from herdr_routines.cli import default_log_path
from herdr_routines.config import default_repos_dir
from herdr_routines.findings import default_findings_dir
from herdr_routines.history import default_history_path
from herdr_routines.self_update import default_state_path
from herdr_routines.tick import default_lock_path

SRC = Path(herdr_routines.__file__).resolve().parent

each_path = pytest.mark.parametrize(
    ("path_of", "name"),
    [
        (default_claims_path, "pick-feature-claims.json"),
        (default_log_path, "herdr-routines.log"),
        (default_repos_dir, "repos"),
        (default_findings_dir, "findings"),
        (default_history_path, "history.jsonl"),
        (default_state_path, "self-update.json"),
        (default_lock_path, "tick.lock"),
    ],
)


@each_path
def test_path_is_in_the_plugin_state_dir(
    path_of: Callable[[], Path],
    name: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("HERDR_PLUGIN_STATE_DIR", str(tmp_path / "plugin"))
    assert path_of() == tmp_path / "plugin" / name


@each_path
def test_path_is_under_home_without_the_variable(
    path_of: Callable[[], Path],
    name: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.delenv("HERDR_PLUGIN_STATE_DIR")
    monkeypatch.setenv("HOME", str(tmp_path))
    assert path_of() == tmp_path / ".local/state/herdr-routines" / name


@each_path
def test_an_empty_variable_counts_as_unset(
    path_of: Callable[[], Path],
    name: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("HERDR_PLUGIN_STATE_DIR", "")
    monkeypatch.setenv("HOME", str(tmp_path))
    assert path_of() == tmp_path / ".local/state/herdr-routines" / name


@each_path
def test_a_leading_tilde_is_not_expanded(
    path_of: Callable[[], Path], name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HERDR_PLUGIN_STATE_DIR", "~/s")
    assert path_of() == Path("~/s") / name


def test_one_module_reads_the_variable() -> None:
    """Docstrings and help texts name the variable inside a longer string, so only the
    code that looks it up matches."""
    readers = [
        path.stem
        for path in sorted(SRC.glob("*.py"))
        if any(
            isinstance(node, ast.Constant) and node.value == "HERDR_PLUGIN_STATE_DIR"
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        )
    ]
    assert readers == ["state_dir"]
