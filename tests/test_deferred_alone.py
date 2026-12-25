"""One run of named tests, and what it may be taken for (`ci.alone`, `ci.flaky_rerun`).

A run that neither passed nor failed a test is no pass: read as one it made a test flaky, and the
waiting merges settled on a test nobody saw pass (review of B29e239b4b5).
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from ddflow.config import Config
from ddflow.services import deferred as D
from ddflow.services.ci import flaky_rerun as FR
from ddflow.services.ci.alone import Runs, Seen, Spent, looker

CMD = f"{sys.executable} -m pytest -q -p no:cacheprovider tests"
CASES = (
    "import pytest\n\n\n@pytest.mark.parametrize('n', [{0}])\ndef test_p(n):\n    assert n < 3\n"
)


def _look(tmp_path: Path, body: str, cap: int = 9):
    (tmp_path / "tests").mkdir(exist_ok=True)
    (tmp_path / "tests" / "test_a.py").write_text(body)
    runs = Runs(cap)
    return looker(CMD, {}, Config(), runs), runs


def test_it_says_which_of_several_tests_failed_in_one_run(tmp_path):
    look, runs = _look(tmp_path, "def test_a():\n    pass\n\n\ndef test_b():\n    assert 0\n")
    ids = [f"tests/test_a.py::test_{n}" for n in "abc"]
    got = look(tmp_path, ids)
    assert (set(got.passed), set(got.failed), set(got.absent)) == ({ids[0]}, {ids[1]}, {ids[2]})
    assert runs.spent == 1 and not got.why


@pytest.mark.parametrize(("cases", "absent"), [("1, 2", True), ("1, 2, 5", False)])
def test_a_case_that_is_not_there_yet_is_absent_never_passed(tmp_path, cases, absent):
    look, _ = _look(tmp_path, CASES.format(cases))
    one = "tests/test_a.py::test_p[5]"
    got = look(tmp_path, [one])
    assert one not in got.passed
    assert (one in got.absent) is absent and (one in got.failed) is not absent


@pytest.mark.parametrize(
    "body",
    [
        "import pytest\n\n\n@pytest.mark.skip\ndef test_a():\n    pass\n",
        "import nowhere_at_all\n\n\ndef test_a():\n    pass\n",
    ],
    ids=["skipped", "does-not-load"],
)
def test_a_test_that_did_not_run_did_not_pass(tmp_path, body):
    look, _ = _look(tmp_path, body)
    assert not look(tmp_path, ["tests/test_a.py::test_a"]).passed


@pytest.mark.parametrize("option", ["-x", "--maxfail=1"])
def test_a_command_that_stops_at_its_first_failure_hides_no_test(tmp_path, option):
    """The tests after the first failure never ran: they were taken for passed."""
    (tmp_path / "tests").mkdir()
    body = "def test_a():\n    assert 0\n\n\ndef test_b():\n    assert 0\n\n\ndef test_c():\n    pass\n"
    (tmp_path / "tests" / "test_a.py").write_text(body)
    look = looker(f"{CMD} {option}", {}, Config(), Runs(9))
    a, b, c = (f"tests/test_a.py::test_{n}" for n in "abc")
    got = look(tmp_path, [a, b, c])
    assert b not in got.passed
    assert got.why or (set(got.failed), set(got.passed)) == ({a, b}, {c})


def test_a_spent_budget_stops_the_search(tmp_path):
    look, _ = _look(tmp_path, "def test_a():\n    pass\n", cap=0)
    with pytest.raises(Spent):
        look(tmp_path, ["tests/test_a.py::test_a"])


def _answers(*seen: Seen):
    left = list(seen)
    return lambda _tree, _ids: left.pop(0)


BOTH = Seen(passed=frozenset({"a", "b"}))
PASS_A = Seen(passed=frozenset({"a"}))


@pytest.mark.parametrize("second", [Seen(), Seen(absent=frozenset({"a"})), Seen(why="killed")])
def test_no_answer_alone_is_no_pass(second):
    got = FR.rerun(Path("."), ["a"], _answers(PASS_A, PASS_A, second), 5)
    assert got.why and not got.flaky


def test_a_failing_test_the_first_rerun_says_nothing_of_settles_nothing():
    got = FR.rerun(Path("."), ["a", "b"], _answers(PASS_A), 5)
    assert "no answer for b" in got.why and not got.flaky


def test_a_failure_already_seen_again_is_kept_when_a_later_run_gives_no_answer():
    fails = Seen(failed=frozenset({"a"}))
    got = FR.rerun(Path("."), ["a", "b"], _answers(BOTH, fails, Seen(why="killed")), 5)
    assert got.again == ("a",) and "killed" in got.why


@pytest.mark.parametrize(
    "row", [None, "x", {}, {"at": [1.0], "said": "x"}, {"at": "nan", "said": "x"}]
)
def test_a_damaged_last_result_says_nothing(tmp_path, row):
    store = D.Store(tmp_path / "d.json")
    store._change(lambda data: {**data, "last_result": row})
    assert store.last_result() == (0.0, "")
