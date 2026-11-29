"""Bug Bb049f0ae06: a triage probe that names a test must name one that exists."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_review_triage import OK, _full_review, _setup, _triage

from ddflow.infra.log import EventLog


def _triaged(repo) -> int:
    return len([e for e in EventLog(repo).read_all() if e.kind == "review.triaged"])


def test_a_confirmed_probe_naming_a_missing_test_node_is_refused(repo, tmp_path):
    _setup(repo, tmp_path)
    _full_review(repo)
    (repo / "tests").mkdir()
    (repo / "tests" / "test_real.py").write_text(
        "import unittest\n\nclass TestA:\n    def test_real(self):\n        pass\n\n"
        "class TestB:\n    pass\n\nclass TestC(unittest.TestCase):\n    pass\n"
    )
    for probe in (
        "tests/test_real.py::test_no_such_test_exists",
        "tests/test_nowhere_at_all.py::test_x",
        "tests/test_real.py::TestB::test_real",
        "tests/test_real.py::TestA::test_from_nowhere",
        "test_no_such_test_exists passes",
    ):
        out = _triage(repo, 1, "confirmed", probe)
        assert out.exit != OK, probe
        out = _triage(repo, 1, "refuted", probe)
        assert out.exit != OK and "probe names" in out.reason + out.data.get("text", ""), (
            probe,
            out,
        )
    assert _triaged(repo) == 0


def test_a_probe_naming_an_existing_test_or_plain_command_is_accepted(repo, tmp_path):
    _setup(repo, tmp_path)
    _full_review(repo)
    (repo / "tests").mkdir()
    (repo / "tests" / "test_real.py").write_text(
        "class TestA:\n    def test_real(self):\n        pass\n"
    )
    (repo / "tests" / "test_other_module.py").write_text(
        "from tests.base_mod import Base\n\ndef test_fn():\n    pass\n\nclass TestKid(Base):\n    pass\n"
    )
    (repo / "tests" / "base_mod.py").write_text(
        "class Base:\n    def test_from_base(self):\n        pass\n"
    )
    for probe in (
        "pytest tests/test_other_module.py::test_fn",
        "tests/test_real.py::TestA::test_real",
        "`pytest tests/test_real.py::TestA::test_real`",
        "tests/test_other_module.py::TestKid::test_from_base",
        "pytest -k test_other_module",
        "pytest tests/test_real.py ok: test_real",
    ):
        assert _triage(repo, 1, "confirmed", probe, replace=True).exit == OK, probe
    assert _triage(repo, 2, "refuted", "`pytest -k two`: nothing there").exit == OK
