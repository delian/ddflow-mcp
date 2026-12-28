"""B-unit-tests-gate-defaults-to-whole-suite: a gate run never starts a whole suite nobody asked for.

Seen 2026-12-24 08:45: the item's selected ci FAILED on two guards, its change touched a hub, and
the unit_tests gate widened to the whole suite; the same failure had started a second whole suite
on a copy of the base. Both now need the project's configuration or the caller to ask. Otherwise
the gate runs the tests it can name and is `partial`, left to the scheduled run, never `passed`.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace as NS

import pytest
from conftest import run_cli
from helpers import git_quiet as _git

from ddflow.api.gates import _run as GRUN
from ddflow.config import Config
from ddflow.core.model import GateRecord, Item
from ddflow.services import testscope as TSC
from ddflow.services.gates import deferred_outcome as DO
from ddflow.services.gates.defs import GateDef
from ddflow.services.testselect import Selected, Selection

SUITE = "pytest -q tests"
HUB = "a hub module changed: ddflow.services.gates (261 importing files)"


@pytest.fixture
def scope_of(monkeypatch, tmp_path):
    """The unit_tests scope of a bug fix with a stubbed selection and tree."""
    monkeypatch.setattr(TSC, "changed_lines", lambda *a: 400)
    monkeypatch.setattr(TSC, "_trivial_kind", lambda *a: "")
    monkeypatch.setattr(TSC, "_is_trivial", lambda *a: False)
    monkeypatch.setattr(TSC, "_pipeline", lambda *a: ["ci", "unit_tests"])
    monkeypatch.setattr(TSC.G, "tree_identity", lambda t: "abc+clean")
    monkeypatch.setattr(TSC.W, "repo_root", lambda t: tmp_path)

    def scope(ci, sel, *, fixes=("B1",), interval=14400, knob="selected", command=SUITE, **item):
        monkeypatch.setattr(TSC, "select", lambda *a, **k: sel)
        cfg = Config()
        cfg.gates.unit_tests_scope = knob
        cfg.ci.full_suite_interval_s = interval
        it = Item(id="T1", kind=item.pop("kind", "task"), title="t", fixes=list(fixes), base="main")
        it.branch = "ddflow/T1"  # its merge requests the scheduled run
        if ci is not None:
            it.gates["ci"] = ci
        st = NS(bugs={"B1": NS(regression_tests=["tests/test_reg.py::test_r"])}, items={})
        return TSC.unit_tests_scope(cfg, st, it, command, tmp_path)

    return scope


def _ci(outcome: str, scope: str = "selected", **more) -> GateRecord:
    ran = {"scope": scope, "sha": "abc", **more}
    return GateRecord("ci", outcome=outcome, evidence={"ci_scope": ran, "tree_sha": "abc+clean"})


def _hub(*tests: str) -> Selection:
    return Selection("main", tests=[Selected(t, "imports it") for t in tests], full=HUB)


# --- which tests ----------------------------------------------------------------------------


def test_a_failed_ci_and_a_hub_change_run_the_selection_never_the_whole_suite(scope_of):
    """The 08:45 case: ci deferred its suite but FAILED, so nothing said `partial` yet."""
    sc = scope_of(_ci("failed", deferred=True), _hub("tests/test_a.py"))
    assert (sc.scope, sc.deferred) == ("selected", True), sc
    assert "tests/test_a.py" in sc.command and "tests/test_reg.py::test_r" in sc.command
    assert sc.command.split()[-1] != "tests" and HUB in sc.why


SELECTIONS = {
    "git-cannot-say": None,
    "hub": _hub("tests/test_a.py"),
    "hub-no-test": _hub(),
    "nothing-reached": Selection("main"),
    "over-budget": Selection(
        "main", tests=[Selected("tests/test_a.py", "")], cut=[Selected("tests/test_far.py", "")]
    ),
}
CIS = {
    "none": None,
    "failed-selected": _ci("failed"),
    "failed-deferred": _ci("failed", deferred=True),
    "failed-full": _ci("failed", "full"),
    "partial": _ci("partial"),
    "partial-deferred": _ci("partial", deferred=True),
    "passed-selected": _ci("passed"),
    "passed-full-no-summary": _ci("passed", "full"),
    "unavailable": _ci("unavailable"),
}


@pytest.mark.parametrize("fixes", [("B1",), ()], ids=["bug-fix", "larger-task"])
@pytest.mark.parametrize("command", [SUITE, "go test ./..."])
@pytest.mark.parametrize("sel", SELECTIONS)
@pytest.mark.parametrize("ci", CIS)
def test_no_ci_state_and_no_selection_leads_to_an_unasked_whole_suite(
    scope_of, ci, sel, command, fixes
):
    sc = scope_of(CIS[ci], SELECTIONS[sel], command=command, fixes=fixes)
    # `full` with needs_ci is the refusal (`gate run` starts nothing and says to rerun ci)
    assert sc.scope != "full" or sc.needs_ci, sc
    if sc.scope == "selected":
        assert sc.command and sc.command != command, sc


def test_with_no_test_to_name_nothing_runs_and_the_gate_awaits_the_run(scope_of):
    sc = scope_of(_ci("failed"), _hub(), fixes=())
    assert sc.scope == "deferred" and "scheduled run" in sc.why and not sc.command


@pytest.mark.parametrize("ci", [_ci("failed", deferred=True), _ci("partial", deferred=True)])
@pytest.mark.parametrize("tests", [(), ("tests/test_a.py",)])
def test_the_reason_of_a_left_suite_offers_no_way_to_run_it(scope_of, ci, tests):
    """The gate's status prints it, and a lane took such words for leave to (Bccb3adbd24)."""
    sc = scope_of(ci, _hub(*tests))
    assert "go on with the next gate" in sc.why, sc
    assert "unit_tests_scope" not in sc.why and "--full" not in sc.why, sc


def test_a_failed_ci_over_the_budget_does_not_run_the_cut_tests_too(scope_of):
    sc = scope_of(_ci("failed"), SELECTIONS["over-budget"], fixes=())
    assert "tests/test_far.py" not in sc.command and sc.deferred
    assert [t.path for t in sc.cut] == ["tests/test_far.py"]


@pytest.mark.parametrize(
    "asked", [{"knob": "full"}, {"interval": 0}, {"kind": "phase"}], ids=["knob", "off", "phase"]
)
def test_a_whole_suite_the_project_asks_for_still_runs(scope_of, asked):
    assert scope_of(_ci("failed"), _hub("tests/test_a.py"), **asked).scope == "full"


def test_a_command_that_is_no_suite_still_runs_as_written(scope_of):
    assert scope_of(_ci("failed"), _hub(), fixes=(), command="true").scope == "full"


# --- what is recorded -----------------------------------------------------------------------


def test_only_a_pass_of_the_named_tests_becomes_partial_and_awaits_the_run():
    part = TSC.Scope("selected", "x", command="pytest a.py", deferred=True)
    ev: dict = {}
    outcome, reason = DO.settle_unit_tests("passed", part, ev)
    assert outcome == "partial" and "scheduled" in reason and ev["deferred"] is True
    ev = {}  # a baseline-red partial: accepted on its own terms, the suite still owed beside it
    assert DO.settle_unit_tests("partial", part, ev)[0] == "partial"
    assert ev == {DO.SUITE_OWED: True}
    for other in ("failed", "unavailable"):
        ev = {}
        assert DO.settle_unit_tests(other, part, ev) == (other, "") and not ev
    whole = TSC.Scope("selected", "x", command="pytest a.py")
    assert DO.settle_unit_tests("passed", whole, {}) == ("passed", "")
    assert DO.settle_unit_tests("passed", None, {}) == ("passed", "")


def test_the_partial_awaits_the_scheduled_run_and_a_baseline_red_one_does_not():
    it = Item(id="T1", kind="task", title="t")
    it.gates["unit_tests"] = GateRecord(
        "unit_tests", outcome="partial", evidence={"scope": "selected", "deferred": True}
    )
    assert DO.awaits_deferred_run(it, "unit_tests")
    it.gates["unit_tests"].evidence = {"scope": "selected"}
    assert not DO.awaits_deferred_run(it, "unit_tests")


# --- said before it starts ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("gate", "command", "scope", "said"),
    [
        ("unit_tests", SUITE, TSC.Scope("full", "the knob says full"), True),
        ("unit_tests", SUITE, TSC.Scope("selected", "x", command="pytest a.py"), False),
        ("unit_tests", "true", TSC.Scope("full", "x"), False),
        ("ci", "ddflow ci run --full", None, True),
        ("ci", "ddflow ci run", None, False),
    ],
)
def test_a_whole_suite_run_is_announced_before_it_starts(gate, command, scope, said):
    heard: list[str] = []
    GRUN._announce_whole_suite(NS(id=gate, command=command), scope, heard.append)
    assert bool(heard) is said
    if said:
        assert "WHOLE suite" in heard[0] and command in heard[0]


@pytest.mark.parametrize("forced", [False, True])
def test_force_is_the_callers_way_to_ask_for_the_whole_suite(monkeypatch, forced):
    part = TSC.Scope("selected", "a hub", command="pytest a.py", deferred=True)
    monkeypatch.setattr(TSC, "unit_tests_scope", lambda *a: part)
    gdef = GateDef(id="unit_tests", command=SUITE)
    scope, got, _ = GRUN._scoped(None, None, None, None, NS(id="T1"), gdef, None, {}, forced)
    assert (scope.scope, got.command) == (
        ("full", SUITE) if forced else ("selected", "pytest a.py")
    )


# --- end to end -----------------------------------------------------------------------------

RUNNER = """#!/bin/sh
echo "$*" >> "$(dirname "$0")/../ran.log"
echo "1 passed in 0.01s"
"""


def test_the_gate_run_after_a_failed_ci_starts_no_whole_suite(tmp_path, repo, monkeypatch):
    bin_ = tmp_path / "fakebin" / "bin"
    bin_.mkdir(parents=True)
    (bin_ / "pytest").write_text(RUNNER)
    (bin_ / "pytest").chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.delenv("CLAUDECODE", raising=False)
    monkeypatch.delenv("DDFLOW_AGENT", raising=False)
    run_cli(repo, "init")
    (repo / "tests").mkdir(exist_ok=True)
    (repo / "hub.py").write_text("A = 1\n")
    for i in range(3):
        (repo / "tests" / f"test_{i}.py").write_text("import hub\n\ndef test_x():\n    pass\n")
    (repo / "tests" / "test_far.py").write_text("def test_far():\n    pass\n")
    (repo / ".ddflow" / "config.toml").write_text(
        '[gates]\ntask_pipeline = ["ci", "unit_tests", "merge"]\nunit_tests_hub_importers = 2\n'
        f'[gate.unit_tests]\ncommand = "{SUITE}"\n'
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "project")
    run_cli(repo, "task", "add", "T1", "--title", "t", "--globs", "hub.py")
    assert run_cli(repo, "claim", "T1")[0] == 0
    tree = Path(json.loads(run_cli(repo, "--json", "show", "T1")[1])["worktree"])
    tree = tree if tree.is_absolute() else repo / tree
    (tree / "hub.py").write_text("A = 2\n")
    _git(tree, "add", "-A")
    _git(tree, "commit", "-qm", "a hub change")
    monkeypatch.setattr(TSC, "_ci_failed_selected", lambda it: True)
    from ddflow.api import gates as AG

    done = AG.run(repo, "T1", "unit_tests")
    ran = (tmp_path / "fakebin" / "ran.log").read_text().splitlines()
    ran = [r for r in ran if r != "--version"]  # the probe that asks whether pytest is there
    assert ran and all("tests/test_0.py" in r and "test_far" not in r for r in ran), ran
    assert done.exit == 2 and done.data["outcome"] == "partial", done.data
    rec = json.loads(run_cli(repo, "--json", "show", "T1")[1])["gates"]["unit_tests"]
    assert rec["outcome"] == "partial" and "scheduled" in rec["reason"], rec


# --- after the merge ------------------------------------------------------------------------


@pytest.mark.parametrize("owed", [True, False])
def test_a_merge_requests_the_scheduled_run_when_only_unit_tests_was_left_to_it(
    repo, monkeypatch, owed
):
    """ci PASSED its selection, unit_tests is the partial one: with no request nothing would ever
    settle it. An ordinary partial (a person's to accept) requests nothing."""
    from ddflow.api.lifecycle import merge
    from ddflow.infra.log import EventLog
    from ddflow.services.ci import deferred_run as DR

    run_cli(repo, "init")
    (repo / ".ddflow" / "config.toml").write_text(
        '[gates]\ntask_pipeline = ["ci", "unit_tests", "merge"]\n'
        f'[gate.unit_tests]\ncommand = "{SUITE}"\n[merge]\nrequire_gates = "warn"\n'
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "project")
    run_cli(repo, "task", "add", "T1", "--title", "t", "--globs", "x.py")
    assert run_cli(repo, "claim", "T1")[0] == 0
    tree = Path(json.loads(run_cli(repo, "--json", "show", "T1")[1])["worktree"])
    tree = tree if tree.is_absolute() else repo / tree
    (tree / "x.py").write_text("A = 1\n")
    _git(tree, "add", "-A")
    _git(tree, "commit", "-qm", "x")
    log = EventLog(repo)
    log.append("gate.passed", "T1", {"gate": "ci", "evidence": {"ci_scope": {"scope": "selected"}}})
    left = {"scope": "selected", **({"deferred": True} if owed else {})}
    log.append("gate.partial", "T1", {"gate": "unit_tests", "evidence": left, "reason": "left"})
    monkeypatch.setattr(DR, "start_if_due", lambda *a, **k: "not started in a test")
    done = merge(repo, "T1")
    assert done.exit == 0, (done.reason, done.data)
    held = [r.item for r in DR.store_for(repo).requests()]
    assert held == (["T1"] if owed else [])


def _landed(ci: str, *, owed: bool = True, sha: str = "a" * 40) -> Item:
    it = Item(id="T1", kind="task", title="t")
    it.merged_sha = sha
    it.gates["ci"] = _ci(ci, **({"deferred": True} if ci == "partial" else {}))
    left = {"scope": "selected", **({"deferred": True} if owed else {})}
    it.gates["unit_tests"] = GateRecord("unit_tests", outcome="partial", evidence=left)
    return it


@pytest.mark.parametrize("owed", [True, False])
def test_a_lost_request_is_rebuilt_from_a_unit_tests_partial_too(tmp_path, owed):
    from ddflow.services import deferred as D
    from ddflow.services.ci import deferred_run as DR

    store = D.Store(tmp_path / "deferred.json")
    DR.rebuild_from_gates(store, {"T1": _landed("passed", owed=owed)}, now=1.0)
    assert [r.item for r in store.requests()] == (["T1"] if owed else [])


@pytest.mark.parametrize("state", ["passed", "failed"])
@pytest.mark.parametrize(
    ("ci", "settled"), [("passed", ["unit_tests"]), ("partial", ["ci", "unit_tests"])]
)
def test_the_scheduled_run_settles_only_the_gates_left_to_it(monkeypatch, state, ci, settled):
    """A ci that passed its own selection keeps that record, whatever the whole suite says."""
    from ddflow.api import cirun_deferred as CD

    wrote: list[tuple[str, str]] = []
    st = NS(items={"T1": _landed(ci)})
    monkeypatch.setattr(CD, "_load", lambda *a: (None, None, st))
    monkeypatch.setattr(
        CD,
        "record",
        lambda r, i, gate, *, outcome, **k: wrote.append((gate, outcome)) or NS(ok=True),
    )
    CD.record_deferred_outcome(Path("."), "T1", state, NS(why="", failing=(), evidence={}))
    assert wrote == [(gate, state) for gate in settled]


# --- the base -------------------------------------------------------------------------------


def test_no_whole_suite_measures_the_base_unless_the_project_says_so(monkeypatch):
    monkeypatch.delenv("DDFLOW_BASELINE_MEASURE", raising=False)
    assert Config().baseline.measure == "off"
