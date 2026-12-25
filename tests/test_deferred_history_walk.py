"""A real failure: the search walks main's own history (B29e239b4b5, operator answer Q0e487cdecb).

The old search built combinations of merges by cherry-pick; with 118 waiting merges nearly none could
be built, its 40 runs were spent, and every merge waited. The commits of main exist: the search finds
the landing at which each failing test starts to fail. The merges before it settle as passed, that
merge is failed, and the later ones wait for the next run.
"""

from __future__ import annotations

from contextlib import nullcontext

import pytest
from helpers import git as _git
from test_deferred_flaky import (  # noqa: F401 -- project: a fixture
    _bugs,
    _outcome,
    _pending,
    config,
    fails_on,
    project,
)

from ddflow.api import cirun
from ddflow.services.ci.alone import Seen
from ddflow.services.ci.history_walk import walk

BAD = "def test_{0}():\n    assert False\n"
GUARD = "import pathlib\n\n\ndef test_v():\n    assert not list(pathlib.Path(__file__).parents[1].glob('bad_*'))\n"


def _all(repo, items: str) -> dict[str, str]:
    return {i: _outcome(repo, i) for i in items.split()}


def test_earlier_merges_pass_the_guilty_one_fails_and_later_ones_wait(repo, project):  # noqa: F811
    project("P", {"tests/test_v.py": GUARD})
    # both edit one line: neither can be cherry-picked without the other
    project("Q", {"shared.py": "A = 1\n"})
    project("BAD", {"shared.py": "A = 2\n", "bad_x": "x\n"})
    project("R", {"shared.py": "A = 3\n"})
    out = cirun.deferred(repo, run=True)
    assert out.exit == 1 and out.data["state"] == "failed"
    assert _all(repo, "P Q BAD R") == {
        "P": "passed",
        "Q": "passed",
        "BAD": "failed",
        "R": "partial",
    }
    assert _pending(repo) == ["R"]
    (bug,) = _bugs(repo)
    assert "BAD" in bug.title and "R" not in bug.title.split("suspects:")[1].split()


def test_a_test_that_fails_from_its_first_day_blames_the_merge_that_added_it(repo, project):  # noqa: F811
    project("Q", {"q.py": "Q = 1\n"})
    project("BAD", {"tests/test_n.py": BAD.format("n")})
    cirun.deferred(repo, run=True)
    assert _all(repo, "Q BAD") == {"Q": "passed", "BAD": "failed"}


def test_two_failures_are_two_guilty_merges(repo, project):  # noqa: F811
    project("Q", {"q.py": "Q = 1\n"})
    project("ONE", {"tests/test_one.py": BAD.format("one")})
    project("MID", {"m.py": "M = 1\n"})
    project("TWO", {"tests/test_two.py": BAD.format("two")})
    cirun.deferred(repo, run=True)
    assert _all(repo, "Q ONE MID TWO") == {
        "Q": "passed", "ONE": "failed", "MID": "partial", "TWO": "failed",
    }  # fmt: skip


def test_a_failure_no_waiting_merge_brought_blames_nobody(repo, project):  # noqa: F811
    """A commit made by hand between two merges: the merges before it pass, the rest wait."""
    project("P", {"tests/test_v.py": GUARD})
    (repo / "bad_hand").write_text("x\n")
    _git(repo, "add", "bad_hand")
    _git(repo, "commit", "-qm", "by hand")
    project("R", {"r.py": "R = 1\n"})
    cirun.deferred(repo, run=True)
    assert _all(repo, "P R") == {"P": "passed", "R": "partial"}


def test_a_failure_older_than_every_waiting_merge_settles_nobody(repo, project):  # noqa: F811
    (repo / "tests" / "test_old.py").write_text(BAD.format("old"))
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "old failure")
    project("P", {"p.py": "P = 1\n"})
    out = cirun.deferred(repo, run=True)
    assert _outcome(repo, "P") == "partial" and "before" in out.reason, out.reason


def test_many_merges_need_few_runs(repo, project):  # noqa: F811
    project("P", {"tests/test_v.py": GUARD})
    names = [f"M{n:02d}" for n in range(20)]
    for n in names:
        project(n, {"shared.py": f"A = '{n}'\n", **({"bad_x": "x\n"} if n == "M13" else {})})
    config(repo, "full_suite_probe_max = 16\n")
    cirun.deferred(repo, run=True)
    got = _all(repo, " ".join(names))
    assert [n for n in names if got[n] == "failed"] == ["M13"], got
    assert all(got[n] == "passed" for n in names[:13]) and got["M14"] == "partial"


def test_a_spent_budget_settles_nobody_and_says_so(repo, project):  # noqa: F811
    project("P", {"tests/test_v.py": GUARD})
    project("BAD", {"bad_x": "x\n"})
    config(repo, "full_suite_probe_max = 1\n")
    out = cirun.deferred(repo, run=True)
    assert _all(repo, "P BAD") == {"P": "partial", "BAD": "partial"}
    assert "full_suite_probe_max" in out.reason


@pytest.mark.parametrize("limit", [5, 0])
def test_a_flaky_test_beside_a_real_failure(repo, project, tmp_path, limit):  # noqa: F811
    """Within the limit the walk still settles the earlier merges; past it nothing settles."""
    project("ADDS", {"tests/test_f.py": fails_on(tmp_path, "f", 1)})
    project("Q", {"q.py": "Q = 1\n"})
    project("BAD", {"tests/test_n.py": BAD.format("n")})
    config(repo, f"full_suite_flaky_max = {limit}\n")
    out = cirun.deferred(repo, run=True)
    assert out.data["state"] == "failed" and out.data["flaky"] == (
        ["tests/test_f.py::test_f"] if limit else []
    )
    want = {"ADDS": "partial", "Q": "passed", "BAD": "failed"}
    assert _all(repo, "ADDS Q BAD") == (want if limit else dict.fromkeys(want, "partial"))


def test_a_failure_newer_than_every_waiting_merge_clears_them_all(repo, project):  # noqa: F811
    project("P", {"tests/test_v.py": GUARD})
    project("Q", {"q.py": "Q = 1\n"})
    (repo / "bad_hand").write_text("x\n")
    _git(repo, "add", "bad_hand")
    _git(repo, "commit", "-qm", "by hand, after the last merge")
    out = cirun.deferred(repo, run=True)
    assert out.data["state"] == "failed" and _all(repo, "P Q") == {"P": "passed", "Q": "passed"}


@pytest.mark.parametrize("why", ["", None])
def test_a_checkout_that_failed_without_a_reason_clears_nobody(why):
    """No tree means nothing ran; a missing reason must not read as "no test failed"."""
    got = walk(
        "h", ["a", "b"], ["t"], lambda _tree, _ids: Seen(), lambda _c: nullcontext((None, why))
    )
    assert not got.decided and got.cleared == 0 and got.lost
    assert "no tree could be made" in got.why


def test_a_failure_that_names_no_test_is_undecided():
    got = walk("h", ["a"], [], lambda _tree, _ids: Seen(), lambda _c: nullcontext((None, "x")))
    assert not got.decided and got.cleared == 0 and got.why
