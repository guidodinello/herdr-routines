"""The shape of the package's import graph (issues 110 and 111).

No module may import, directly or through others, a module that imports it. An import
inside a function counts: it is how a cycle stays hidden until the next refactor.
`github` is a leaf, so that any module can depend on it.
"""

import ast
import subprocess
import sys
from pathlib import Path

import pytest

import herdr_routines

PACKAGE = "herdr_routines"
SRC = Path(herdr_routines.__file__).resolve().parent
MODULES = frozenset(path.stem for path in SRC.glob("*.py"))


def _imported_siblings(path: Path) -> set[str]:
    """The modules of this package that `path` imports, at any depth of the file."""
    imported: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            dotted = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            # The package is flat, so a relative import is relative to the package.
            module = node.module or ""
            if node.level:
                module = f"{PACKAGE}.{module}".rstrip(".")
            if module == PACKAGE:
                # `from herdr_routines import gc, verify`; any other name is the
                # package's own, which lives in `__init__`.
                dotted = [
                    f"{PACKAGE}.{a.name if a.name in MODULES else '__init__'}"
                    for a in node.names
                ]
            else:
                dotted = [module]
        else:
            continue
        imported.update(
            name.split(".")[1] for name in dotted if name.startswith(f"{PACKAGE}.")
        )
    return imported


GRAPH = {path.stem: _imported_siblings(path) for path in sorted(SRC.glob("*.py"))}


def _reachable(start: str) -> set[str]:
    seen: set[str] = set()
    todo = list(GRAPH.get(start, ()))
    while todo:
        module = todo.pop()
        if module not in seen:
            seen.add(module)
            todo.extend(GRAPH.get(module, ()))
    return seen


def test_no_module_imports_itself_through_others() -> None:
    in_a_cycle = sorted(module for module in GRAPH if module in _reachable(module))
    assert in_a_cycle == []


def test_github_imports_no_sibling() -> None:
    assert GRAPH["github"] == set()


@pytest.mark.parametrize("module", ["pipeline_state", "gc", "pick_feature"])
def test_file_only_modules_do_not_load_the_herdr_client(module: str) -> None:
    """`gc` and `pick-feature` must work with no Herdr server, and read pipeline runs
    through `pipeline_state`. A fresh process: this one has imported everything."""
    code = f"import sys, {PACKAGE}.{module}\nprint('{PACKAGE}.herdr' in sys.modules)"
    proc = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=True
    )
    assert proc.stdout.strip() == "False"
