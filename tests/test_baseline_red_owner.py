"""A red test is linked to an open bug only when that bug can be about this failure (Bf3ccd61521: a wrong
assertion was accepted as baseline-red under a bug about the test's timeout, and nobody filed main's)."""

from __future__ import annotations

import pytest
from conftest import run_cli
from test_gate_baseline_red import ID, _project

from ddflow.api import gate_baseline as GB
from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.services.baseline_owner import another_kind

TIMEOUT = "Failed: Timeout (>420.0s) from pytest-timeout."
ASSERTION = "AssertionError: assert 'names' == 'reads'"
SLOW_BUG = f"under load {ID} hit the 420 s test timeout; it passes alone"


@pytest.fixture
def named(repo):
    """A project with one open bug whose text names the test; how it is worded is the argument."""
    _project(repo)

    def found(summary: str) -> str:
        code, out, err = run_cli(repo, "bug", "found", "--id", "B-old", "--summary", summary)
        assert code == 0, out + err
        return "B-old"

    return found


@pytest.mark.parametrize(
    ("bug", "failure", "owned"),
    [
        (SLOW_BUG, ASSERTION, False),
        (SLOW_BUG, TIMEOUT, True),
        (f"{ID} fails on main: a wrong assertion", TIMEOUT, False),
        (f"{ID} fails on main: a wrong assertion", ASSERTION, True),
        (SLOW_BUG, "AssertionError: assert 'request timed out' == 'ok'", False),
        (SLOW_BUG, "", True),  # what failed is not known: naming the test has to do
    ],
)
def test_a_bug_about_another_kind_of_failure_does_not_own_it(repo, named, bug, failure, owned):
    known, sigs = named(bug), {ID: failure} if failure else {}
    assert GB._linked(repo, "worker", [ID], sigs) == (known if owned else "")
    assert GB._unowned(repo, "worker", [ID], sigs) == ([] if owned else [ID])


def test_a_word_in_a_tests_name_says_nothing_about_its_failure():
    named = "tests/test_lock.py::test_a_timeout_is_kept[time out] gives the wrong answer"
    assert not another_kind(named, ASSERTION) and another_kind(named, TIMEOUT)


@pytest.mark.parametrize(
    ("text", "timed"),
    [
        ("test_timeout: expected 2, got 3", False),
        ("it reports the wrong time output", False),
        ("two timeouts under load", True),
        ("two TimeoutErrors under load", True),
        ("subprocess.TimeoutExpired after 5 s", True),
        ("panic: test timed out after 10m0s", True),
        ("Exceeded timeout of 5000 ms for a test.", True),
    ],
)
def test_what_reads_as_running_out_of_time(text, timed):
    """pytest, Python, Go and Jest say it in their own words; a name or a longer word does not."""
    assert another_kind(text, ASSERTION) is timed


@pytest.mark.parametrize(
    "failure",
    [
        r"AssertionError: assert 'it\'s timed out' == 'ok'",
        "E   assert wait() == timeout",
        r"""ValueError: got "a \"timeout\" value" for x""",
    ],
)
def test_a_value_that_speaks_of_a_timeout_is_no_timeout(failure):
    assert another_kind(SLOW_BUG, failure)


def test_a_bug_that_quotes_a_timeout_as_a_value_is_about_no_timeout():
    bug = f"{ID} fails: AssertionError: assert 'request timed out' == 'ok'"
    assert another_kind(bug, TIMEOUT) and not another_kind(bug, ASSERTION)


def test_the_real_failure_gets_a_bug_of_its_own_linked_to_the_other(repo, named):
    """The two share the test's name, which reads like a duplicate; it is filed all the same, once."""
    named(SLOW_BUG)
    found = {"base": "main", "base_sha": "1" * 40}
    new = GB._file(repo, "worker", "T1", "ci", [ID], found, GB._mentions(repo, "worker", [ID]))
    assert new and "not_filed" not in found, found
    st = fold(EventLog(repo).read_all(), strict=False)
    assert st.bugs[new].test_ids == [ID] and st.bugs["B-old"].open
    assert GB._linked(repo, "worker", [ID], {ID: ASSERTION}) == new, "the next run finds it"
    assert GB._linked(repo, "worker", [ID], {ID: TIMEOUT}) == new, "measured, so it owns the test"
