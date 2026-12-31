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
from helpers import git

from ddflow.infra import worktree as W

GOVERNS = ("tests/**", "scripts/**")
ROOT = Path(__file__).resolve().parents[1]
BASELINE = ROOT / "tests" / "ports_baseline.toml"
TREES = ("tests", "scripts")
#: Folders whose modules tests import by their bare names.
ON_THE_PATH = (
    "tests",
    "scripts",
    "demos",
    "tests/compat/mcp",
    "tests/fixtures/xagent",
    "tests/fixtures/fake_agents",
)
SYSTEM = frozenset({"os", "socket", "subprocess", "tempfile"})

#: Files on the list when the operator adopted it (Q04647029a0). One that landed later, before this
#: guard did, is under [decided] (Qf8f08bda54).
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
    "tests/_cli_server.py": "forks a ready ddflow for each call, for tests/_cli_helpers.py",
    "tests/_templates.py": "builds prepared projects and copies them",
    "tests/_isolation.py": "keeps the suite off the real repository",
    "tests/marked_ancestors_seam.py": "ends the search for an agent's marker at the suite",
    "tests/_wait.py": "scales a wait with the load of the host",
}
#: `tests/test_adapter_<family>*.py`: the tests of an adapter use the real thing they test.
ADAPTER_TEST = "test_adapter_"


def _imported(source: str) -> set[str]:
    """The dotted names ``source`` imports, wherever the import stands."""
    found = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            found |= {alias.name for alias in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            found |= {f"{node.module}.{alias.name}" for alias in node.names}
    return found


def _modules(folder: Path) -> set[str]:
    """What a bare import finds when ``folder`` is on the import path."""
    inside = folder.iterdir() if folder.is_dir() else ()
    return {p.stem for p in inside if p.is_dir() or p.suffix == ".py"}


def _neighbours(path: Path) -> set[str]:
    """What the test file ``path`` finds beside it: pytest puts its folder on the import path,
    unless the folder is a package."""
    return set() if (path.parent / "__init__.py").exists() else _modules(path.parent)


def _own(root: Path) -> set[str]:
    """Names a bare import finds in this repository from anywhere: its top directories, and what
    lies in a folder the tests put on the import path. (A file also finds its neighbours.)"""
    found = {p.name for p in root.iterdir() if p.is_dir()}
    return found.union(*(_modules(root / folder) for folder in ON_THE_PATH))


def is_adapter_test(root: Path, path: Path, source: str) -> bool:
    """Whether ``path`` is the test of an adapter there is, and uses the adapters: the name alone
    would open a door for any test."""
    if path.parent != root / "tests" or not path.stem.startswith(ADAPTER_TEST):
        return False
    subject = path.stem.removeprefix(ADAPTER_TEST)
    families = _modules(root / "ddflow" / "adapters") - {"__init__", "__pycache__"}
    if not any(subject == one or subject.startswith(f"{one}_") for one in families):
        return False
    return any(f"{one}.".startswith("ddflow.adapters.") for one in _imported(source))


def needs_port(source: str, own: set[str]) -> list[str]:
    """What ``source`` imports that only a port or a helper may."""
    return sorted(
        name
        for name in {one.partition(".")[0] for one in _imported(source)}
        if name in SYSTEM
        or not (name in sys.stdlib_module_names or name in own or name in FRAMEWORK)
    )


def _test_files(root: Path) -> list[Path]:
    """The committed (or added) Python files of the test trees: another test may write one there and
    take it away again. A folder that is no repository of its own is read as it stands."""
    if (root / ".git").exists() and (known := W.git_paths(root, "ls-files", *TREES)) is not None:
        return sorted(p for one in known if (p := root / one).suffix == ".py" and p.is_file())
    return sorted(p for tree in TREES for p in (root / tree).rglob("*.py"))


def measure(root: Path) -> dict[str, list[str]]:
    """Each file outside the exceptions that imports such a package -> which ones."""
    own, found = _own(root), {}
    for path in _test_files(root):
        rel = path.relative_to(root)
        source = path.read_text("utf-8")
        if rel.as_posix() in HELPERS or is_adapter_test(root, path, source):
            continue
        if names := needs_port(source, own | _neighbours(path)):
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
    (tmp_path / "scripts/tool.py").write_text("import tempfile\n")
    listed = {"tests/test_old.py": ["os"], "tests/test_fixed.py": ["os"]}
    new, gone = problems(measure(tmp_path), listed)
    assert new == [
        "scripts/tool.py: tempfile",
        "tests/test_new.py: subprocess",
        "tests/test_old.py: socket",
    ]
    assert gone == ["tests/test_fixed.py: os"]


def test_only_the_test_of_an_adapter_there_is_may_use_the_real_thing(tmp_path):
    (tmp_path / "ddflow/adapters").mkdir(parents=True)
    (tmp_path / "ddflow/adapters/http.py").touch()
    (tmp_path / "ddflow/adapters/NOTES.txt").touch()
    uses = "import socket\nfrom ddflow.adapters import http\n"
    plants = {
        "tests/test_adapter_http.py": uses,
        "tests/test_adapter_http_proxy.py": uses,
        "tests/test_adapter_unrelated.py": uses,
        "tests/test_adapter_httpish.py": uses,
        "tests/sub/tests/test_adapter_http.py": uses,
        "scripts/tests/test_adapter_http.py": uses,
        "tests/test_adapter_http_none.py": "import socket\n",
        "tests/test_adapter_http_said.py": "import socket  # not of ddflow.adapters\n",
        "tests/test_adapter_NOTES.py": uses,
    }
    for file, source in plants.items():
        (tmp_path / file).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / file).write_text(source)
    allowed = {"tests/test_adapter_http.py", "tests/test_adapter_http_proxy.py"}
    assert set(plants) - set(measure(tmp_path)) == allowed


def test_a_module_deep_in_a_tree_does_not_hide_a_package_of_its_name(tmp_path):
    (tmp_path / "tests/sub").mkdir(parents=True)
    (tmp_path / "tests/sub/httpx.py").touch()
    (tmp_path / "tests/test_new.py").write_text("import httpx\n")
    assert measure(tmp_path) == {"tests/test_new.py": ["httpx"]}


def test_a_neighbour_is_found_in_a_folder_and_not_in_a_package(tmp_path):
    for folder in ("plain", "package"):
        (tmp_path / "tests" / folder).mkdir(parents=True)
        (tmp_path / "tests" / folder / "httpx.py").touch()
        (tmp_path / "tests" / folder / "test_new.py").write_text("import httpx\n")
    (tmp_path / "tests/package/__init__.py").touch()
    assert measure(tmp_path) == {"tests/package/test_new.py": ["httpx"]}


def test_a_file_another_test_writes_meanwhile_is_not_read(repo):
    """In the suite's own tree another test writes a probe into `tests/` and takes it away again
    (B97b65c7ad6: a full run failed on it). What is committed is what counts."""
    (repo / "tests").mkdir()
    (repo / "tests" / "test_kept.py").write_text("import socket\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "files")
    (repo / "tests" / "_probe_1.py").write_text("import os\n")
    assert measure(repo) == {"tests/test_kept.py": ["socket"]}
