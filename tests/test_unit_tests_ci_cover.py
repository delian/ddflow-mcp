"""When a recorded ci run stands in for the unit_tests gate, and when it does not: not for a failure that
came after it (Becacc5e96b), yes for a whole suite whose tests hook passed (Ba630a3fd6c), and yes for a
branch that only took over the main ci had merged it with (B-unit-tests-refuses-ci-tested-tree)."""

from __future__ import annotations

from types import SimpleNamespace as NS

import pytest
from helpers import git as _git

from ddflow.api.gates import _run as RUN
from ddflow.api.gates import _suite_left as LEFT
from ddflow.config import Config
from ddflow.core import blobref as BR
from ddflow.core.model import GateRecord, GateRun, Item
from ddflow.services import ci_scope as CS
from ddflow.services import gate_accept as GA
from ddflow.services import testscope as TSC
from ddflow.services.ci import runner as CR
from ddflow.services.gates import tree_identity
from ddflow.services.testselect import Selected, Selection

SUITE = "pytest -q tests"
EARLY, LATE = "2026-12-24T07:00:00Z", "2026-12-24T07:20:00Z"
GONE = {BR.KEY: f"{BR.ALGO}:{'0' * 64}"}  # an out-of-line value whose blob is not there
BAD = "tests/test_a.py::test_x"


@pytest.fixture
def tree(tmp_path):
    """A branch `work` whose ci merged it with a newer main, and the tree that merge made."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "T")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_a.py").write_text("def test_x(): pass\n")
    (repo / "code.py").write_text("A = 1\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "init")
    _git(repo, "branch", "work")
    (repo / "other.py").write_text("B = 1\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "main moved")
    _git(repo, "checkout", "-q", "work")
    (repo / "code.py").write_text("A = 2\n")
    _git(repo, "commit", "-qam", "work")
    return repo


def _rev(repo, what="HEAD") -> str:
    return _git(repo, "rev-parse", what).strip()


def _ci(repo, outcome="passed", *, at=EARLY, scope="selected", tested="", **more) -> GateRecord:
    ran = {"scope": scope, "sha": _rev(repo), "tests": ["tests/test_a.py"], **more}
    run = {"tested_sha": tested, "tree": _rev(repo, f"{tested}^{{tree}}")} if tested else {}
    ev = {"ci_scope": ran, "ci_run": run, "tree_sha": tree_identity(repo)}
    return GateRecord("ci", outcome=outcome, evidence=ev, at=at)


def _unit(outcome="failed", *, at=LATE, **ev) -> GateRecord:
    return GateRecord("unit_tests", outcome=outcome, evidence=ev, at=at)


def _scope(repo, monkeypatch, *, ci, unit=None, command=SUITE, before=()):
    monkeypatch.setattr(TSC, "_pipeline", lambda *a: ["ci", "unit_tests"])
    monkeypatch.setattr(
        TSC, "select", lambda *a, **k: Selection("main", tests=[Selected("tests/test_a.py", "")])
    )
    it = Item(id="T1", kind="task", title="t", fixes=[], base="main")
    it.branch = "ddflow/T1"
    it.gates["ci"] = ci
    it.gate_history = [GateRun("unit_tests", r.outcome, r.at, r.evidence) for r in before]
    if unit is not None:
        it.gates["unit_tests"] = unit
    return TSC.unit_tests_scope(Config(), NS(bugs={}, items={}), it, command, repo)


# --- a failure newer than the run that is said to cover it ------------------------------------


def test_a_failure_after_the_ci_run_is_run_again_not_covered(tree, monkeypatch):
    sc = _scope(tree, monkeypatch, ci=_ci(tree), unit=_unit(failed_tests=[BAD]))
    assert sc.scope == "selected" and BAD in sc.command, sc
    assert [t.path for t in sc.tests] == [BAD] and "failed after" in sc.why, sc


@pytest.mark.parametrize(
    ("then", "scope"),
    [
        ("unavailable", "selected"),
        ("skipped", "selected"),
        ("passed", "covered"),
        ("partial", "selected"),
    ],
)
def test_a_retry_that_did_not_pass_does_not_settle_the_failure(tree, monkeypatch, then, scope):
    failed, retry = _unit(failed_tests=[BAD]), _unit(then, at="2026-12-24T07:40:00Z")
    sc = _scope(tree, monkeypatch, ci=_ci(tree), unit=retry, before=[failed, retry])
    assert sc.scope == scope, sc
    assert scope == "covered" or BAD in sc.command, sc


def test_a_failure_runs_again_beside_the_tests_ci_left_out(tree, monkeypatch):
    """The covering run took one test, the selection has another by now: running only that one would
    settle the gate without the test that failed."""
    left = _unit(failed_tests=["tests/test_z.py::test_z"])
    sc = _scope(tree, monkeypatch, ci=_ci(tree, tests=["tests/test_z.py"]), unit=left)
    assert [t.path for t in sc.tests] == ["tests/test_a.py", "tests/test_z.py::test_z"], sc
    assert "tests/test_a.py" in sc.command and "tests/test_z.py::test_z" in sc.command, sc
    held = _scope(tree, monkeypatch, ci=_ci(tree, tests=[]), unit=_unit(failed_tests=[BAD]))
    assert [t.path for t in held.tests] == ["tests/test_a.py"], "its whole file runs already"


@pytest.mark.parametrize(
    "ev",
    [{}, {"failed_tests": [BAD], "failed_tests_more": 7}, {"failed_tests": GONE},
     {"failed_tests": [BAD], "failed_tests_more": GONE},
     {"failed_tests": [BAD], "command": "pytest -x tests"}],
)  # fmt: skip
def test_a_failure_nobody_can_name_in_full_asks_for_a_new_ci(tree, monkeypatch, ev):
    sc = _scope(tree, monkeypatch, ci=_ci(tree), unit=_unit(**ev))
    assert sc.needs_ci and not sc.command and "failed after" in sc.why, sc


def test_so_does_one_whose_tests_the_command_cannot_be_narrowed_to(tree, monkeypatch):
    left = _unit(failed_tests=["case 7"])
    sc = _scope(tree, monkeypatch, ci=_ci(tree), unit=left, command="make check")
    assert sc.needs_ci and not sc.command and "takes no test ids" in sc.why, sc


@pytest.mark.parametrize("unit", [None, _unit(at=EARLY), _unit("passed"), _unit("partial")])
def test_an_older_failure_or_none_leaves_the_cover(tree, monkeypatch, unit):
    ci = _ci(tree, at=LATE if unit is not None and unit.outcome == "failed" else EARLY)
    sc = _scope(tree, monkeypatch, ci=ci, unit=unit)
    assert sc.scope == "covered" and sc.covered_by.startswith("ci selected run"), sc


# --- a whole suite whose tests hook passed -----------------------------------------------------

PRE_PUSH = "pre-commit run --hook-stage pre-push --all-files"


@pytest.mark.parametrize(
    ("hooks", "cmd", "scope", "proof"),
    [
        ({"lint": True, "unit tests (CI)": True}, PRE_PUSH, "full", True),
        ({"lint": True}, PRE_PUSH, "full", False),  # skipped: it is not in the list
        ({"attest dependencies": True, "latest schema": True}, PRE_PUSH, "full", False),
        ({"lint": True, "unit tests (CI)": False}, PRE_PUSH, "full", False),
        ({"unit tests (CI)": True}, "make check", "full", False),
        ({"unit tests (CI)": True}, PRE_PUSH, "selected", False),
    ],
)
def test_a_whole_suite_run_says_whether_its_tests_hook_passed(hooks, cmd, scope, proof):
    checks = [CR.Check(name, ok) for name, ok in hooks.items()]
    assert CR.suite_passed(cmd, CS.Plan(scope, ""), checks) is proof
    assert CR.suite_passed(cmd, None, checks) is False


def test_a_whole_suite_whose_hook_passed_covers_the_gate(tree, monkeypatch):
    sc = _scope(tree, monkeypatch, ci=_ci(tree, scope="full", suite="passed"))
    assert sc.scope == "covered" and sc.covered_by.startswith("ci full run"), sc
    bare = _scope(tree, monkeypatch, ci=_ci(tree, scope="full"))
    assert bare.scope != "covered", bare


def test_a_summary_that_cannot_be_read_shows_no_suite_run(tree, monkeypatch):
    ci = _ci(tree, scope="full")
    ci.evidence["summary"] = GONE
    assert _scope(tree, monkeypatch, ci=ci).scope != "covered"
    ci.evidence["summary"] = ["3 passed in 1s"]
    assert _scope(tree, monkeypatch, ci=ci).scope == "covered"


# --- a whole suite that failed only where the base fails -----------------------------------------


def _red_ci(repo, *, scope="full", red=True, **more) -> GateRecord:
    ci = _ci(repo, "partial", scope=scope, **more)
    ci.reason = f"baseline-red: {BAD}, bug B1"
    auto = {"accepted": True, "ids": [BAD]}
    ci.evidence |= {"summary": ["1 failed, 9 passed in 2s"], "failed_tests": [BAD],
                    "baseline": {"red": red, "ids": [BAD], "bug": "B1", "auto": auto}}  # fmt: skip
    return ci


def test_a_whole_suite_red_only_as_the_base_is_not_run_again(tree, monkeypatch):
    sc = _scope(tree, monkeypatch, ci=_red_ci(tree))
    assert sc.scope == "covered" and sc.covered_by.startswith("ci full run") and not sc.command, sc
    assert sc.red.startswith("baseline-red") and sc.evidence()["baseline"]["red"] is True, sc


@pytest.mark.parametrize("ci", [{"scope": "selected"}, {"red": False}, {"summary": GONE}])
def test_any_other_partial_ci_still_leaves_tests_to_run(tree, monkeypatch, ci):
    gone = ci.pop("summary", None)
    record = _red_ci(tree, **ci)
    if gone:
        record.evidence["summary"] = gone
    sc = _scope(tree, monkeypatch, ci=record)
    assert sc.scope != "covered" and not getattr(sc, "red", ""), sc


def test_a_failure_newer_than_it_is_run_again_all_the_same(tree, monkeypatch):
    other = "tests/test_z.py::test_z"
    sc = _scope(tree, monkeypatch, ci=_red_ci(tree), unit=_unit(failed_tests=[other]))
    assert sc.scope == "selected" and other in sc.command and not sc.red, sc


def test_nor_does_it_cover_a_tree_that_changed_since(tree, monkeypatch):
    ci = _red_ci(tree)
    (tree / "code.py").write_text("A = 3\n")
    _git(tree, "commit", "-qam", "more work")
    assert _scope(tree, monkeypatch, ci=ci).scope != "covered"


def test_the_gate_is_then_partial_as_ci_is_and_never_passed(tree, monkeypatch):
    """It is accepted, or not, on the measurement ci made."""
    kept = []
    monkeypatch.setattr(LEFT.R, "record_measured", lambda *a, **k: kept.append((a[5], k)))
    told = []
    monkeypatch.setattr(LEFT, "notify_auto", lambda *a: told.append((len(kept), *a[1:])))
    sc = _scope(tree, monkeypatch, ci=_red_ci(tree))
    out = RUN._covered_by_ci(
        NS(agent_id="me"), Config(), tree, NS(id="T1"), "unit_tests", tree, sc, [], False
    )
    assert [o for o, _ in kept] == ["partial"] and out.data["outcome"] == "partial", out
    assert told == [(1, "me", "T1", "unit_tests")], (
        "its automatic acceptance is told, once recorded"
    )
    assert out.exit == 2 and kept[0][1]["reason"].startswith("baseline-red"), kept
    it = Item(id="T1", kind="task", title="t", fixes=[], base="main")
    it.gates["unit_tests"] = GateRecord(
        "unit_tests", outcome="partial", evidence=kept[0][1]["evidence"]
    )
    assert GA.auto_ids(it, "unit_tests", Config()) == [BAD]


# --- the tree ci tested ------------------------------------------------------------------------


def _merged_by_ci(repo) -> str:
    """The commit ci made of the branch and main, which no branch holds."""
    made = _git(repo, "merge-tree", "--write-tree", "work", "main").split()[0]
    return _git(repo, "commit-tree", made, "-p", "work", "-p", "main", "-m", "ci").strip()


@pytest.mark.parametrize("outcome", ["passed", "partial"])
def test_a_branch_that_took_over_the_main_ci_tested_needs_no_new_ci(tree, monkeypatch, outcome):
    ci = _ci(tree, outcome, tested=_merged_by_ci(tree))
    _git(tree, "merge", "-q", "--no-edit", "main")
    (tree / ".ddflow" / "events").mkdir(parents=True)
    (tree / ".ddflow" / "events" / "a.jsonl").write_text("{}\n")
    _git(tree, "add", "-A")
    _git(tree, "commit", "-qm", "ddflow's own files")
    sc = _scope(tree, monkeypatch, ci=ci)
    assert not sc.needs_ci, sc
    assert sc.scope == ("covered" if outcome == "passed" else "selected"), sc


@pytest.mark.parametrize("change", ["committed", "uncommitted"])
def test_any_other_change_still_does(tree, monkeypatch, change):
    ci = _ci(tree, tested=_merged_by_ci(tree))
    _git(tree, "merge", "-q", "--no-edit", "main")
    (tree / "code.py").write_text("A = 3\n")
    if change == "committed":
        _git(tree, "commit", "-qam", "more work")
    sc = _scope(tree, monkeypatch, ci=ci)
    assert sc.needs_ci and "rerun ci" in sc.why, sc


@pytest.mark.parametrize("run", [{"tested_sha": "0" * 40, "tree": "0" * 40}, GONE])
def test_a_tested_commit_that_is_gone_proves_nothing(tree, monkeypatch, run):
    ci = _ci(tree, tested=_merged_by_ci(tree))
    ci.evidence["ci_run"] = run
    _git(tree, "merge", "-q", "--no-edit", "main")
    assert _scope(tree, monkeypatch, ci=ci).needs_ci
