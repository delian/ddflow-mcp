"""B-landed-check-wrong-commit: a later re-pin is not the repair of an older failure.

A repeatedly stale pin can go from red to green for unrelated reasons. ``--landed`` must
compare the failure on its first parent with the failure captured when the bug was filed,
not accept every red-to-green transition as a repair of that particular report. A recorded
verification override remains available for a data-only fix a person has reviewed.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli
from test_bug_regression_verified import OK, REFUSED, _commit

from ddflow import api
from ddflow.infra import worktree as W
from ddflow.infra.log import EventLog

TEST = "tests/test_setup_pin.py::test_the_transcript_pin"
HELPER = "def transcript():\n    return {value!r}\n"


def _cli(repo: Path, *args: str) -> None:
    code, out, err = run_cli(repo, *args)
    assert code == OK, (args, out, err)


def _pin_source(kind: str) -> str:
    expected = {
        "sidecar": "Path(__file__).with_suffix('.txt').read_text()",
        "outside-tests": "(Path(__file__).parents[1] / 'expected_setup_pin.txt').read_text()",
        "literal": "'new transcript\\n'",
    }[kind]
    return (
        "from pathlib import Path\n\n"
        "from helpers import transcript\n\n\n"
        "def test_the_transcript_pin():\n"
        f"    assert transcript() == {expected}\n"
    )


def _set_expectation(repo: Path, kind: str, value: str) -> None:
    if kind == "literal":
        (repo / "tests" / "test_setup_pin.py").write_text(
            _pin_source(kind).replace("new transcript", value.strip())
        )
        return
    target = repo / "tests" / "test_setup_pin.txt"
    if kind == "outside-tests":
        target = repo / "expected_setup_pin.txt"
    target.write_text(value)


def _history(repo: Path, *, re_record: bool, kind: str = "sidecar", traceback: bool = True) -> str:
    """Build a real repair, then optionally make the same pin stale and re-record it."""
    _cli(repo, "init")
    options = "-q" if traceback else "-q --tb=no"
    _cli(
        repo, "config", "--set", "gate.unit_tests.command", f"{sys.executable} -m pytest {options}"
    )
    tests = repo / "tests"
    tests.mkdir()
    (tests / "test_setup_pin.py").write_text(_pin_source(kind))
    _set_expectation(repo, kind, "new transcript\n")
    (tests / "helpers.py").write_text(HELPER.format(value="old transcript\n"))
    _commit(repo, "the original failing transcript pin")
    _cli(repo, "bug", "found", "--id", "B1", "--summary", "the transcript behaviour is wrong")

    (tests / "helpers.py").write_text(HELPER.format(value="new transcript\n"))
    _commit(repo, "repair the transcript behaviour")
    repair = W.rev(repo, "HEAD")
    if not re_record:
        return repair

    _set_expectation(repo, kind, "old transcript\n")
    _commit(repo, "an independent change makes the pin stale again")
    _set_expectation(repo, kind, "new transcript\n")
    _commit(repo, "re-record the transcript expectation")
    return W.rev(repo, "HEAD")


def test_a_test_helper_repair_is_an_eligible_landing(repo):
    """Tests can import executable helpers not named like pytest modules."""
    repair = _history(repo, re_record=False)

    out = api.bug_fixed(repo, "B1", regression_test=TEST, landed=repair)

    assert out.exit == OK, out.reason
    assert out.data["regression_verified"] == "verified", out.data


def test_suppressed_assertion_text_does_not_disable_attribution(repo):
    """A current --tb=no preference cannot turn a captured old failure into a new test."""
    re_record = _history(repo, re_record=True, traceback=False)

    out = api.bug_fixed(repo, "B1", regression_test=TEST, landed=re_record)

    assert out.exit == REFUSED, out
    assert "different failure" in out.reason, out.reason
    assert not [e for e in EventLog(repo).read_all() if e.kind == "bug.fixed"]


@pytest.mark.parametrize("kind", ["sidecar", "outside-tests", "literal"])
def test_a_later_re_record_of_a_different_failure_is_refused(repo, kind):
    re_record = _history(repo, re_record=True, kind=kind)

    out = api.bug_fixed(repo, "B1", regression_test=TEST, landed=re_record)

    assert out.exit == REFUSED, out
    assert "different failure" in out.reason, out.reason
    assert "--skip-regression-verify" in out.reason, out.reason
    assert not [e for e in EventLog(repo).read_all() if e.kind == "bug.fixed"]
    if kind == "sidecar":
        reviewed = api.bug_fixed(
            repo,
            "B1",
            regression_test=TEST,
            landed=re_record,
            verify_regression=False,
            verify_reason="a person reviewed the data-only re-record",
        )
        assert reviewed.exit == OK, reviewed.reason
        assert reviewed.data["regression_verified"] == "overridden", reviewed.data
