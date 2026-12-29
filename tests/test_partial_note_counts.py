"""B-partial-ci-note-miscounts-passed: the note of a partial gate counts every run of its output.

ci runs the suite and then the whole-tree checks, each with a verdict line of its own. The counts
of all lines were read as one text, where the last `N passed` replaced the ones before it: a run
of 41020 passed tests was noted as `552 passed`."""

from __future__ import annotations

import pytest

from ddflow.services.gates.testcmd import coverage_of

SUITE = "1 failed, 41020 passed, 176 skipped, 4 xfailed, 123 warnings in 2986.81s (0:49:46)"
TREE = "552 passed in 79.56s (0:01:19)"


@pytest.mark.parametrize(
    ("lines", "said"),
    [
        ([SUITE, TREE], "1 failed, 41572 passed, 176 skipped, 4 xfailed"),
        # a failed run's line is printed again where its failures are told
        ([SUITE, SUITE, TREE], "1 failed, 41572 passed, 176 skipped, 4 xfailed"),
        ([SUITE, TREE, SUITE, TREE], "1 failed, 41572 passed, 176 skipped, 4 xfailed"),
        (["2 errors in 1.2s", "1 error, 3 passed in 4.0s"], "3 error, 3 passed"),
        (["16 failed, 572 passed in 5.2s"], "16 failed, 572 passed"),
        (["Ran 12 tests in 0.1s"], ""),
        ([], ""),
    ],
)
def test_the_counts_of_every_run_are_added_and_a_repeated_line_counts_once(lines, said):
    assert coverage_of({"summary": lines}) == said


def test_no_summary_at_all_says_nothing():
    assert coverage_of({}) == "" and coverage_of({"summary": None}) == ""
