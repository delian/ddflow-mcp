"""What one scheduled whole-suite run settles, and for which landing, through the real command.

Three defects shared the settlement (reviewed 2026-12-24):

* Be2e5635e6f: a COMPLETED item was never settled. The record was refused ("T1 is complete"), nobody
  read the refusal, the request came back from the gates and the suite ran again every interval.
* Bd0c8c45346: requests were settled by item, not by item and landing, so an item that landed again
  during a run was passed by a run that never held its second landing.
* B58aa26bce9: the member search took the order of the requests for the order of the landings, so a
  merge that broke a test could be recorded passed.
"""

from __future__ import annotations

import sys

import pytest
from conftest import run_cli
from helpers import git as _git

from ddflow.api import cirun
from ddflow.api._base import _load
from ddflow.infra.log import EventLog
from ddflow.services import deferred as D
from ddflow.services.ci import deferred_run as DR

LEFT = {"scope": "selected", "deferred": True}


@pytest.fixture
def project(repo, monkeypatch):
    """A pytest project; ``land(item, files)`` commits on main as the item's landing and leaves
    its unit_tests gate to the scheduled run."""
    monkeypatch.delenv("CLAUDECODE", raising=False)
    monkeypatch.delenv("DDFLOW_AGENT", raising=False)
    run_cli(repo, "init")
    (repo / "tests").mkdir(exist_ok=True)
    (repo / "tests" / "test_base.py").write_text("def test_base():\n    pass\n")
    (repo / ".ddflow" / "config.toml").write_text(
        '[gates]\ntask_pipeline = ["unit_tests", "merge"]\n'
        f'[gate.unit_tests]\ncommand = "{sys.executable} -m pytest -q -p no:cacheprovider tests"\n'
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "project")

    def land(item: str, files: dict[str, str], *, complete=False) -> str:
        for name, text in files.items():
            (repo / name).write_text(text)
        _git(repo, "add", *files)
        _git(repo, "commit", "-qm", f"merge {item}")
        sha = _git(repo, "rev-parse", "HEAD").strip()
        log = EventLog(repo)
        if item not in _load(repo, "")[2].items:
            log.append("task.added", item, {"title": item, "globs": [f"{item}.py"]})
        log.append("worktree.merged", item, {"sha": sha, "base": "main"})
        log.append("gate.partial", item, {"gate": "unit_tests", "evidence": LEFT, "reason": "left"})
        if complete:
            log.append("item.completed", item, {"deferred_covered": ["unit_tests"]})
        return sha

    return land


def _outcome(repo, item: str) -> str:
    return _load(repo, "")[2].items[item].gates["unit_tests"].outcome


def _pending(repo) -> list[tuple[str, str]]:
    return [(r.item, r.sha) for r in DR.store_for(repo).requests()]


# --- a completed item (Be2e5635e6f) ------------------------------------------------------------


def test_a_completed_item_is_settled_and_the_suite_does_not_run_again(repo, project):
    project("T1", {"a.py": "A = 1\n"}, complete=True)
    assert _load(repo, "")[2].items["T1"].state == "done"
    first = cirun.deferred(repo, run=True)
    assert first.data["ran"] and first.data["state"] == "passed"
    assert _outcome(repo, "T1") == "passed"
    again = cirun.deferred(repo, run=True)
    assert again.data["ran"] is False and again.data["pending"] == [], again.data


def test_a_completed_culprit_is_recorded_failed(repo, project):
    project("OK", {"a.py": "A = 1\n"}, complete=True)
    project("BAD", {"tests/test_new.py": "def test_new():\n    assert False\n"}, complete=True)
    assert cirun.deferred(repo, run=True).data["state"] == "failed"
    assert (_outcome(repo, "OK"), _outcome(repo, "BAD")) == ("passed", "failed")


def test_a_result_that_could_not_be_recorded_is_said_and_stays_owed(repo, project, monkeypatch):
    from ddflow.api import cirun_deferred as CD
    from ddflow.core import outcome as O

    project("T1", {"a.py": "A = 1\n"})
    monkeypatch.setattr(CD, "record", lambda *a, **k: O.refused("gate.record", "no can do"))
    got = cirun.deferred(repo, run=True)
    assert "no can do" in str(got.data) + got.reason
    assert [i for i, _ in _pending(repo)] == ["T1"] and _outcome(repo, "T1") == "partial"


# --- the landing that was tested (Bd0c8c45346) --------------------------------------------------


def test_a_second_landing_during_the_run_keeps_its_own_request(repo, project, monkeypatch):
    first = project("T1", {"a.py": "A = 1\n"})
    landed: list[str] = []
    real = D.run_full

    def lands_again(**kw):
        verdict = real(**kw)
        landed.append(project("T1", {"a.py": "A = 2\n"}))
        DR.store_for(repo).add(D.Request("T1", landed[0], 2.0))
        return verdict

    monkeypatch.setattr(D, "run_full", lands_again)
    cirun.deferred(repo, run=True)
    assert first != landed[0]
    assert _pending(repo) == [("T1", landed[0])]
    assert _outcome(repo, "T1") == "partial"  # the gates are the second landing's: not tested yet


def test_an_old_request_does_not_hide_a_newer_landing_from_the_rebuild(repo, project):
    old = project("T1", {"a.py": "A = 1\n"})
    DR.store_for(repo).add(D.Request("T1", old, 1.0))
    new = project("T1", {"a.py": "A = 2\n"})
    DR.rebuild_from_gates(DR.store_for(repo), _load(repo, "")[2].items, now=5.0)
    assert ("T1", new) in _pending(repo)


# --- the order of the landings (B58aa26bce9) ----------------------------------------------------

BREAKS = "def test_{0}():\n    assert False\n"


def _requests(repo, shas: dict[str, str], order: str) -> None:
    """The requests in ``order``, all with one time, as `rebuild_from_gates` makes them."""
    DR.store_for(repo).add_missing([D.Request(i, shas[i], 1.0) for i in order.split()])


@pytest.mark.parametrize("order", ["A B C", "B A C", "C B A"])
def test_every_guilty_merge_is_named_whatever_the_request_order(repo, project, order):
    shas = {
        "A": project("A", {"tests/test_a.py": BREAKS.format("a")}),
        "B": project("B", {"b.py": "B = 1\n"}),
        "C": project("C", {"tests/test_c.py": BREAKS.format("c")}),
    }
    _requests(repo, shas, order)
    cirun.deferred(repo, run=True)
    got = {i: _outcome(repo, i) for i in "ABC"}
    assert got["A"] != "passed" and got["C"] != "passed", got
    assert got == {"A": "failed", "B": "passed", "C": "failed"}


def test_two_breakers_of_one_test_are_both_named(repo, project):
    """Case 2 of the finding: Y and X each break the test, the requests put Y before Q1..Q3."""
    (repo / "v.py").write_text("OK = []\n")
    test = (
        "import pathlib\n\n\ndef test_v():\n"
        "    assert not list(pathlib.Path(__file__).parents[1].glob('break_*'))\n"
    )
    shas = {"P": project("P", {"tests/test_v.py": test, "v.py": "OK = 1\n"})}
    for q in ("Q1", "Q2", "Q3"):
        shas[q] = project(q, {f"{q}.py": "Q = 1\n"})
    for bad in ("Y", "X"):
        shas[bad] = project(bad, {f"break_{bad}": "x\n"})
    _requests(repo, shas, "P Y Q1 Q2 Q3 X")
    cirun.deferred(repo, run=True)
    assert {i: _outcome(repo, i) for i in shas} == {
        "P": "passed", "Q1": "passed", "Q2": "passed", "Q3": "passed", "Y": "failed", "X": "failed",
    }  # fmt: skip


def test_the_search_itself_refuses_members_that_are_not_one_line_of_landings(repo, project):
    """Whoever calls it: a member list out of order must clear nobody."""
    from ddflow.services.ci import member_probe as MP

    base = _git(repo, "rev-parse", "HEAD").strip()
    a = project("A", {"a.py": "A = 1\n"})
    b = project("B", {"b.py": "B = 1\n"})
    ran: list[int] = []
    got = MP.probe_members(
        repo, base, [MP.Member("B", b), MP.Member("A", a)], ["t::x"], lambda *_: ran.append(1)
    )
    assert got.state != MP.FOUND and not got.cleared and set(got.suspects) == {"A", "B"}
    assert "order" in got.why and not ran


def test_a_request_of_an_item_that_is_gone_does_not_stay_owed(repo, project):
    sha = project("T1", {"a.py": "A = 1\n"})
    DR.store_for(repo).add(D.Request("GONE", sha, 1.0))
    assert cirun.deferred(repo, run=True).data["state"] == "passed"
    assert _pending(repo) == []


def test_only_the_runs_own_result_may_be_written_on_a_completed_item(repo, project):
    """The exception for a completed item is the scheduled run's, for a gate left to it."""
    from ddflow.api.gates import Evidence, record
    from ddflow.services.gates.handrecord import CI_RUN

    project("T1", {"a.py": "A = 1\n"}, complete=True)
    ran = {"scope": "deferred-run", "covered": True}

    def write(gate: str, **evidence) -> int:
        return record(
            repo, "T1", gate, outcome="failed", reason="x", evidence=Evidence(**evidence)
        ).exit

    assert write("unit_tests", note="by hand") == 3
    assert write("unit_tests", note="by hand", ci_scope=ran) == 3  # nobody's run
    assert write("unit_tests", note="another run", ran_by=CI_RUN, ci_scope={"scope": "full"}) == 3
    assert write("ci", note="a gate not left to it", ran_by=CI_RUN, ci_scope=ran) == 3
    assert _outcome(repo, "T1") == "partial"
    assert write("unit_tests", note="the run", ran_by=CI_RUN, ci_scope=ran) == 0
    assert _outcome(repo, "T1") == "failed"


@pytest.mark.parametrize(
    ("culprits", "cleared", "context", "want"),
    [
        ((), ("A@1111111111",), (), ()),  # its other landing is still a suspect
        ((), ("A@1111111111", "A@2222222222", "B"), (), ("A", "B")),
        (("A@2222222222",), ("A@1111111111", "B"), (), ("B",)),
        ((), ("B",), ("A@1111111111",), ("B",)),
        ((), ("B", "A@2222222222"), ("A@1111111111",), ("B", "A")),
    ],
)
def test_an_item_is_cleared_only_when_each_of_its_landings_is(culprits, cleared, context, want):
    from ddflow.services.ci import landing_order as LO
    from ddflow.services.ci import member_probe as MP

    one, two, b = (D.Request(i, c * 40, 1.0) for i, c in (("A", "1"), ("A", "2"), ("B", "3")))
    line = [LO.Landing(r.sha, (r,)) for r in (one, two, b)]
    found = MP.Culprit(MP.FOUND, "", culprits=culprits, cleared=cleared, context=context)
    got = D._by_item(found, line)
    assert got.cleared == want
    assert got.culprits == (("A",) if culprits else ())


def test_a_commit_that_landed_two_items_blames_neither():
    from ddflow.services.ci import landing_order as LO
    from ddflow.services.ci import member_probe as MP

    a, b, c = (D.Request(i, s * 40, 1.0) for i, s in (("A", "1"), ("B", "1"), ("C", "2")))
    line = [LO.Landing(a.sha, (a, b)), LO.Landing(c.sha, (c,))]
    got = D._by_item(MP.Culprit(MP.FOUND, "", culprits=("A+B",), cleared=("C",)), line)
    assert (got.culprits, got.cleared, got.suspects) == ((), ("C",), ("A", "B"))


def test_a_result_for_a_landing_the_run_does_not_know_is_not_recorded(repo, project):
    from types import SimpleNamespace as NS

    from ddflow.api.cirun_deferred import item_recorder

    sha = project("T1", {"a.py": "A = 1\n"})
    known = item_recorder(repo, sha, [D.Request("T1", sha, 1.0)], "")
    verdict = NS(why="ok", failing=(), evidence={})
    assert "which landing" in item_recorder(repo, sha, [], "")("T1", "passed", verdict)
    assert _outcome(repo, "T1") == "partial"
    assert known("T1", "passed", verdict) == "" and _outcome(repo, "T1") == "passed"
