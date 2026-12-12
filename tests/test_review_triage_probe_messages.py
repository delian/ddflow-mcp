"""The refusal of a triage probe says what failed to resolve and what is accepted (bugs
B-triage-error-truncates-test-name, B3c2f2fea11).

A probe naming a missing test was refused with the bare words ('probe names test
'test_review'...') and no word on where it looked or what form is accepted; a probe that
mentioned a test FILE by its stem (no .py) read as a missing test.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_review_triage import _full_review, _setup, _triage


def _refusal(repo, probe: str) -> str:
    out = _triage(repo, 1, "refuted", probe)
    assert out.exit != 0, probe
    return out.reason + out.data.get("text", "")


def _project(repo, tmp_path) -> None:
    _setup(repo, tmp_path)
    _full_review(repo)
    (repo / "tests").mkdir()
    (repo / "tests" / "test_real.py").write_text("def test_real():\n    pass\n")
    (repo / "tests" / "test_stemmed.py").write_text("def test_inside():\n    pass\n")


def test_a_missing_node_names_the_whole_id_and_the_accepted_forms(repo, tmp_path):
    _project(repo, tmp_path)
    why = _refusal(repo, "tests/test_real.py::TestB::test_no_such_thing_at_all")
    assert "tests/test_real.py::TestB::test_no_such_thing_at_all" in why, why
    assert "path::node id" in why and "command that was run" in why, why


def test_a_bare_missing_test_name_says_where_it_looked(repo, tmp_path):
    _project(repo, tmp_path)
    why = _refusal(repo, "see test_no_such_test_exists for it")
    assert "'test_no_such_test_exists'" in why and "tests/" in why, why
    assert "path::node id" in why, why


def test_a_test_file_stem_is_answered_with_the_file_and_the_node_form(repo, tmp_path):
    _project(repo, tmp_path)
    why = _refusal(repo, "covered by test_stemmed")  # the stem of tests/test_stemmed.py
    assert "tests/test_stemmed.py::<test name>" in why, why


@pytest.mark.parametrize(
    "node",
    [
        "tests/test_real.py::test_loads_module[module.py]",
        "tests/test_real.py::test_loads_module[*.py]",
    ],
)
def test_a_parametrized_filename_node_remains_a_test_reference(repo, tmp_path, node):
    """B77c339f37e, Bd27fc725c4: a parameter is not a path glob."""
    _project(repo, tmp_path)
    (repo / "tests" / "test_real.py").write_text("def test_loads_module(path):\n    pass\n")
    out = _triage(repo, 1, "refuted", node)
    assert out.exit == 0, out.reason


@pytest.mark.parametrize(
    "pattern",
    ["tests/test_x_*.py", "tests/test_x_*_linux.py", "tests/*/test_x.py", "*test.py", "*_test.py"],
)
def test_a_pytest_glob_is_not_misread_as_a_truncated_test_name(repo, tmp_path, pattern):
    """B9a1eb6fbd8, Bd27fc725c4: explain the glob, not its test_-like prefix."""
    _project(repo, tmp_path)
    why = _refusal(repo, f"{pattern} ... passes")
    assert pattern in why, why
    assert "a glob is not a test reference" in why, why
    assert "test 'test_x_'" not in why, why
    assert "path::node id" in why, why
    assert "test name defined under tests/" in why, why
    assert "command that was run" in why, why


def test_a_missing_node_says_it_looked_in_every_worktree(repo, tmp_path):
    _project(repo, tmp_path)
    why = _refusal(repo, "tests/test_real.py::test_not_there")
    assert "tests/test_real.py::test_not_there" in why, why  # the whole id, not its leaf
    assert "tests/ of every worktree" in why, why


def test_a_node_in_a_file_that_does_not_exist_is_named_whole_and_once(repo, tmp_path):
    """The reported shape: `tests/x.py::name`, with no tests/x.py at all -- mentioned twice,
    and named once."""
    _project(repo, tmp_path)
    out = _triage(repo, 1, "refuted", "tests/x.py::name, and again tests/x.py::name")
    assert out.exit != 0
    assert out.reason.startswith("probe names tests/x.py::name, which"), out.reason
