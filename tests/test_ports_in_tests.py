"""Test code reaches the operating system through a port too (ADP-tests-through-ports).

The operator decided that r-hexagonal-clean-architecture applies to test code (Q49df4f0983) and how
(Q04647029a0): a few shared helpers may touch the system, the files that already did are listed once
in `ports_baseline.toml`, and that list only shrinks. A new test uses the helpers below, pytest's own
`monkeypatch` and `tmp_path`, or a port of `ddflow/adapters` and its fake.

Counted: imports, anywhere in a Python file of `tests/` and `scripts/`, of `os`, `socket`,
`subprocess`, `tempfile` or a third-party package. Portable `pathlib` calls need no port
(D-ports-rule-portable-path-calls). Not seen: an import made from a name in a string, and a script
without the `.py` ending. `demos/` and the root `conftest.py` are outside the rule's paths.
"""

from __future__ import annotations

import ast
import sys
import tomllib
from pathlib import Path

import pytest

GOVERNS = ("tests/**", "scripts/**")
ROOT = Path(__file__).resolve().parents[1]
BASELINE = ROOT / "tests" / "ports_baseline.toml"
TREES = ("tests", "scripts")
SYSTEM = frozenset({"os", "socket", "subprocess", "tempfile"})

#: Files on the list when the operator adopted it (Q04647029a0).
LEGACY_FILES = 774
#: Packages that need no port in a test, and why.
FRAMEWORK = {
    "pytest": "it runs the tests: there is nothing to swap",
    "_pytest": "it runs the tests: there is nothing to swap",
    "hypothesis": "it runs the property tests: there is nothing to swap",
}
#: The helpers that touch the system for all other tests, and what for.
HELPERS = {
    "tests/_cli_helpers.py": "runs ddflow, in a process or here",
    "tests/_templates.py": "builds prepared projects and copies them",
    "tests/_isolation.py": "keeps the suite off the real repository",
    "tests/marked_ancestors_seam.py": "ends the search for an agent's marker at the suite",
    "tests/_wait.py": "scales a wait with the load of the host",
}
#: The tests of an adapter use the real thing: that is what they test.
ADAPTER_TESTS = "tests/test_adapter_*.py"


def _imports(source: str) -> set[str]:
    """The top-level packages ``source`` imports, wherever the import stands."""
    found = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            found |= {alias.name.partition(".")[0] for alias in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            found.add(node.module.partition(".")[0])
    return found


def _own(root: Path) -> set[str]:
    """Names that are this repository's: its top directories, and the modules and packages of the
    trees whose files import one another by their bare names."""
    names = {p.name for p in root.iterdir() if p.is_dir()}
    for tree in (*TREES, "demos"):
        for path in (root / tree).rglob("*.py"):
            names |= {path.stem, path.parent.name}
    return names


def needs_port(source: str, own: set[str]) -> list[str]:
    """What ``source`` imports that only a port or a helper may."""
    return sorted(
        name
        for name in _imports(source)
        if name in SYSTEM
        or not (name in sys.stdlib_module_names or name in own or name in FRAMEWORK)
    )


def measure(root: Path) -> dict[str, list[str]]:
    """Each file outside the exceptions that imports such a package -> which ones."""
    own, found = _own(root), {}
    for path in sorted(p for tree in TREES for p in (root / tree).rglob("*.py")):
        rel = path.relative_to(root)
        if rel.as_posix() in HELPERS or rel.match(ADAPTER_TESTS):
            continue
        if names := needs_port(path.read_text("utf-8"), own):
            found[rel.as_posix()] = names
    return found


def problems(found: dict[str, list[str]], listed: dict[str, list[str]]) -> tuple[list, list]:
    """(new imports, lines to take out of the list)."""
    new = [
        f"{file}: {', '.join(extra)}"
        for file, names in found.items()
        if (extra := sorted(set(names) - set(listed.get(file, ()))))
    ]
    gone = [
        f"{file}: {', '.join(less)}"
        for file, names in listed.items()
        if (less := sorted(set(names) - set(found.get(file, ()))))
    ]
    return new, gone


def _baseline() -> dict[str, dict]:
    return tomllib.loads(BASELINE.read_text("utf-8"))


def _listed(base: dict[str, dict]) -> dict[str, list[str]]:
    return {**base["legacy"], **{file: one["imports"] for file, one in base["decided"].items()}}


def test_no_test_file_reaches_the_system_in_a_new_way():
    new, gone = problems(measure(ROOT), _listed(_baseline()))
    assert not new, (
        "test code goes through a port as well (r-hexagonal-clean-architecture). Use a helper "
        f"({', '.join(HELPERS)}), pytest's monkeypatch and tmp_path, or a port of ddflow/adapters. "
        "A file that cannot goes under [decided] in tests/ports_baseline.toml with its reason and "
        "the operator's decision:\n  " + "\n  ".join(new)
    )
    assert not gone, "good: take these out of tests/ports_baseline.toml:\n  " + "\n  ".join(gone)


def test_each_later_exception_has_a_reason_and_a_decision():
    base = _baseline()
    assert not set(base["legacy"]) & set(base["decided"])
    for file, one in base["decided"].items():
        assert len(one["reason"].split()) > 2 and one["decision"].strip(), file


def test_the_list_only_shrinks():
    """A file that needs an exception later goes under [decided]."""
    assert len(_baseline()["legacy"]) <= LEGACY_FILES


def test_each_helper_is_there_and_needs_its_exception():
    own = _own(ROOT)
    idle = [f for f in HELPERS if not needs_port((ROOT / f).read_text("utf-8"), own)]
    assert not idle, f"take these out of HELPERS: {idle}"


@pytest.mark.parametrize(
    ("source", "names"),
    [
        ("import os", ["os"]),
        ("import os.path as p", ["os"]),
        ("from subprocess import run", ["subprocess"]),
        ("def f():\n    import tempfile", ["tempfile"]),
        ("import socket, requests", ["requests", "socket"]),
        ("import pytest\nfrom hypothesis import given", []),
        ("import json\nfrom pathlib import Path\nPath('a').read_text()", []),
        ("import ddflow.config\nfrom _wait import x\nfrom . import y", []),
        ("text = 'import os'", []),
    ],
)
def test_what_needs_a_port(source, names):
    assert needs_port(source, {"ddflow", "_wait"}) == names


def test_a_planted_import_is_found_and_a_fixed_one_has_to_leave_the_list(tmp_path):
    for tree in TREES:
        (tmp_path / tree).mkdir()
    (tmp_path / "tests/test_new.py").write_text("import subprocess\n")
    (tmp_path / "tests/test_old.py").write_text("import os\nimport socket\n")
    (tmp_path / "tests/test_adapter_x.py").write_text("import socket\n")
    (tmp_path / "scripts/tool.py").write_text("import tempfile\n")
    listed = {"tests/test_old.py": ["os"], "tests/test_fixed.py": ["os"]}
    new, gone = problems(measure(tmp_path), listed)
    assert new == [
        "scripts/tool.py: tempfile",
        "tests/test_new.py: subprocess",
        "tests/test_old.py: socket",
    ]
    assert gone == ["tests/test_fixed.py: os"]
