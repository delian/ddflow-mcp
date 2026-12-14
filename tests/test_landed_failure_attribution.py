"""B-landed-check-wrong-commit: a later re-pin is not the repair of an older failure.

A commit whose only material change is expectation data can make a repeatedly stale pin go
from red to green. ``--landed`` must tie the close to a code or executable-test change, not
accept that transition as proof of a repair. A recorded verification override remains
available for a data-only fix a person has reviewed.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli
from test_bug_regression_verified import OK, REFUSED, _commit

from ddflow import api
from ddflow.infra.log import EventLog

TEST = "tests/test_setup_pin.py::test_the_transcript_pin"
HELPER = "from pathlib import Path\n\n\ndef transcript():\n    return {value!r}\n"
PIN_TEST = (
    "import pathlib\n\n"
    "from test_setup_helper import transcript\n\n\n"
    "def test_the_transcript_pin():\n"
    "    expected = pathlib.Path(__file__).with_suffix('.txt').read_text()\n"
    "    assert transcript() == expected\n"
)


def _cli(repo: Path, *args: str) -> None:
    code, out, err = run_cli(repo, *args)
    assert code == OK, (args, out, err)


def _head(repo: Path) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _history(repo: Path, *, re_record: bool) -> str:
    """Build a real repair, then optionally make the same pin stale and re-record it."""
    _cli(repo, "init")
    _cli(repo, "config", "--set", "gate.unit_tests.command", f"{sys.executable} -m pytest -q")
    tests = repo / "tests"
    tests.mkdir()
    (tests / "test_setup_pin.py").write_text(PIN_TEST)
    (tests / "test_setup_pin.txt").write_text("new transcript\n")
    (tests / "test_setup_helper.py").write_text(HELPER.format(value="old transcript\n"))
    _commit(repo, "the original failing transcript pin")
    _cli(repo, "bug", "found", "--id", "B1", "--summary", "the transcript behaviour is wrong")

    (tests / "test_setup_helper.py").write_text(HELPER.format(value="new transcript\n"))
    _commit(repo, "repair the transcript behaviour")
    repair = _head(repo)
    if not re_record:
        return repair

    (tests / "test_setup_pin.txt").write_text("old transcript\n")
    _commit(repo, "an independent change makes the pin stale again")
    (tests / "test_setup_pin.txt").write_text("new transcript\n")
    _commit(repo, "re-record the transcript expectation")
    return _head(repo)


def test_an_executable_test_repair_is_an_eligible_landing(repo):
    repair = _history(repo, re_record=False)

    out = api.bug_fixed(repo, "B1", regression_test=TEST, landed=repair)

    assert out.exit == OK, out.reason
    assert out.data["regression_verified"] == "verified", out.data


def test_a_later_expectation_only_re_record_is_not_the_reported_repair(repo):
    re_record = _history(repo, re_record=True)

    out = api.bug_fixed(repo, "B1", regression_test=TEST, landed=re_record)

    assert out.exit == REFUSED, out
    assert "only test expectation" in out.reason, out.reason
    assert "--skip-regression-verify" in out.reason, out.reason
    assert not [e for e in EventLog(repo).read_all() if e.kind == "bug.fixed"]
