"""A bare, existing test id is a checkable probe for a numbered triage (bug B0e0e0799e0).

When finding numbers differ per gate, a numbered triage must name the finding's location or key by
digest -- unless the probe names a test that exists in the tree, which can be re-run later. A probe
that is refused is refused loudly: non-zero exit with the reason, nothing recorded.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli
from test_review_triage_combined_numbers import OK, _setup_two_gates, _triaged

import ddflow.api.review as api


def _write_test(repo: Path) -> None:
    (repo / "tests").mkdir(exist_ok=True)
    (repo / "tests" / "test_x.py").write_text("def test_y():\n    assert True\n")


def test_bare_existing_test_id_is_accepted_without_location(repo):
    _setup_two_gates(repo)
    _write_test(repo)
    out = api.triage(
        repo,
        "T1",
        gate="rubber_duck",
        finding=1,
        verdict="confirmed",
        probe="tests/test_x.py::test_y",
    )
    assert out.exit == OK, out
    assert len(_triaged(repo)) == 1


def test_bare_existing_test_id_refutation_is_accepted(repo):
    _setup_two_gates(repo)
    _write_test(repo)
    out = api.triage(
        repo,
        "T1",
        gate="rubber_duck",
        finding=2,
        verdict="refuted",
        probe="tests/test_x.py::test_y",
    )
    assert out.exit == OK, out
    assert len(_triaged(repo)) == 1


def test_missing_test_id_is_refused_loudly(repo):
    _setup_two_gates(repo)
    _write_test(repo)
    out = api.triage(
        repo,
        "T1",
        gate="rubber_duck",
        finding=1,
        verdict="confirmed",
        probe="tests/test_x.py::test_nope",
    )
    assert out.exit != OK
    assert "test_nope" in out.reason + out.data.get("text", "")
    assert _triaged(repo) == []


def test_cli_refusal_exits_nonzero_with_reason(repo):
    _setup_two_gates(repo)
    code, out, err = run_cli(
        repo,
        "review",
        "triage",
        "T1",
        "--gate",
        "rubber_duck",
        "--finding",
        "1",
        "--confirmed",
        "--probe",
        "fixed it somewhere else entirely",
    )
    assert code != 0
    assert "d1.py:5" in out + err
    assert _triaged(repo) == []


def test_cli_bare_test_id_records(repo):
    _setup_two_gates(repo)
    _write_test(repo)
    code, out, err = run_cli(
        repo,
        "review",
        "triage",
        "T1",
        "--gate",
        "rubber_duck",
        "--finding",
        "1",
        "--confirmed",
        "--probe",
        "tests/test_x.py::test_y",
    )
    assert code == 0, out + err
    assert len(_triaged(repo)) == 1


def test_test_id_beside_another_file_location_is_still_refused(repo):
    _setup_two_gates(repo)
    _write_test(repo)
    out = api.triage(
        repo,
        "T1",
        gate="rubber_duck",
        finding=1,
        verdict="confirmed",
        probe="c1.py:10 tests/test_x.py::test_y",
    )
    assert out.exit != OK
    assert _triaged(repo) == []


def test_test_id_beside_a_non_python_path_is_still_refused(repo):
    _setup_two_gates(repo)
    _write_test(repo)
    out = api.triage(
        repo,
        "T1",
        gate="rubber_duck",
        finding=1,
        verdict="confirmed",
        probe="docs/design.md:7 tests/test_x.py::test_y",
    )
    assert out.exit != OK
    assert _triaged(repo) == []


def test_source_node_id_is_not_a_test_id(repo):
    _setup_two_gates(repo)
    (repo / "pkg").mkdir()
    (repo / "pkg" / "queue.py").write_text("class Queue:\n    def push(self):\n        pass\n")
    out = api.triage(
        repo,
        "T1",
        gate="rubber_duck",
        finding=1,
        verdict="confirmed",
        probe="pkg/queue.py::Queue::push",
    )
    assert out.exit != OK
    assert _triaged(repo) == []


def test_test_id_naming_conventions():
    """B23c5c5b4ac: both Python test filename styles work, without every test*.py
    source helper becoming a test."""
    from ddflow.api.review.triaging import _names_only_a_test

    true_ids = (
        "tests/test_x.py::test_y",
        "tests/my_case_test.py::test_y",
        "tests/pkg/another_test.py::test_y",
    )
    for probe in true_ids:
        assert _names_only_a_test(probe), probe

    false_ids = (
        "tests/test.py::test_y",
        "tests/testx.py::test_y",
        "tests/testing.py::test_y",
        "tests/test_x.pyc::test_y",
        "tests/test_x.py::test_y plus pkg/queue.py::Queue::push",
    )
    for probe in false_ids:
        assert not _names_only_a_test(probe), probe


def test_both_correct_basename_forms_can_record(repo):
    from ddflow.api.review.triaging import _names_only_a_test

    for basename in ("test_x.py", "some_test.py"):
        path = repo / "tests" / basename
        (repo / "tests").mkdir(exist_ok=True)
        path.write_text("def test_y():\n    assert True\n")
        assert _names_only_a_test(f"tests/{basename}::test_y")
