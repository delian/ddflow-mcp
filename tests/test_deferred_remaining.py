"""The remaining parts of the deferred whole-suite run (B-deferred-run-remaining).

The scheduled run records each covered item's real outcome on evidence only a ddflow run can
write, a transient read error is not an empty store, the detached run's gate budget is the CI
budget, a measured pass that ran no tests is no green record, and a pending run is said in the
state of main. Nothing here names a language: the suite is whatever `[test_runner]` reads.
"""

from __future__ import annotations

import dataclasses
from types import SimpleNamespace as NS

import pytest
from conftest import run_cli
from helpers import git as _git

from ddflow.api._base import _load
from ddflow.config import Config
from ddflow.services import baseline_measure as BM
from ddflow.services import deferred as D
from ddflow.services import mainwatch as MW
from ddflow.services.gates.defs import GateDef
from ddflow.services.gates.handrecord import CI_RUN


def _item(repo, item="T1"):
    run_cli(repo, "init")
    run_cli(repo, "task", "add", item, "--title", item)


def _ci(repo, item="T1"):
    _log, _cfg, st = _load(repo, "")
    return st.items[item].gates["ci"]


def test_the_scheduled_run_records_a_covered_items_ci_passed_by_a_ddflow_run(repo):
    from ddflow.api import cirun

    _item(repo)
    cirun.record_deferred_outcome(repo, "T1", D.PASSED, NS(why="ok", failing=[]))
    rec = _ci(repo)
    assert rec.outcome == "passed"
    assert rec.evidence["ran_by"] == CI_RUN  # only a ddflow tool may write this field
    assert rec.evidence["ci_scope"]["scope"] == "deferred-run"


def test_a_failed_covered_item_names_the_failing_tests(repo):
    from ddflow.api import cirun

    _item(repo)
    cirun.record_deferred_outcome(repo, "T1", D.FAILED, NS(why="red", failing=["t::a", "t::b"]))
    rec = _ci(repo)
    assert rec.outcome == "failed" and "t::a" in rec.reason


def test_an_item_still_awaiting_keeps_its_partial(repo):
    from ddflow.api import cirun

    _item(repo)
    cirun.record_deferred_outcome(repo, "T1", D.AWAITING, NS(why="", failing=[]))
    assert "ci" not in _load(repo, "")[2].items["T1"].gates


def test_a_transient_read_error_is_not_an_empty_store(tmp_path):
    path = tmp_path / "d.json"
    path.mkdir()  # reading it raises an OSError that is no damage of the content
    with pytest.raises(OSError):
        D.Store(path).requests()
    with pytest.raises(OSError):
        D.Store(path).last_start()


def test_the_detached_run_gets_the_ci_budget(repo, monkeypatch):
    from ddflow.api import cirun
    from ddflow.services.gates import runner as GR

    run_cli(repo, "init")
    run_cli(repo, "config", "gate.unit_tests.command", "pytest -q")
    run_cli(repo, "config", "ci.timeout_s", "777")
    head = _git(repo, "rev-parse", "HEAD")
    D.Store(repo / ".ddflow" / "local" / "deferred.json").add(D.Request("T1", head, 1.0))
    seen: list[GateDef] = []

    def fake(gdef, tree, **kw):
        seen.append(gdef)
        return "passed", {"summary": ["1 passed in 0.1s"], "exit": 0}

    monkeypatch.setattr(GR, "run_command_gate", fake)
    cirun.deferred(repo, run=True)
    assert seen and seen[0].timeout_s == 777


def _cfg_with(**ci):
    cfg = Config()
    return dataclasses.replace(cfg, ci=dataclasses.replace(cfg.ci, **ci))


def test_a_measured_pass_that_ran_no_tests_is_no_green_record(repo):
    def run(gdef, where=None):
        return "passed", {"summary": ["no tests ran in 0.01s"], "exit": 0}

    got = BM.measure_on(
        repo, _git(repo, "rev-parse", "HEAD"), GateDef(id="unit_tests", command="pytest -q"), run
    )
    assert got.complete is False and not got.failures


def test_a_measured_pass_that_ran_tests_stays_complete(repo):
    def run(gdef, where=None):
        return "passed", {"summary": ["3 passed in 0.1s"], "exit": 0}

    got = BM.measure_on(
        repo, _git(repo, "rev-parse", "HEAD"), GateDef(id="unit_tests", command="pytest -q"), run
    )
    assert got.complete is True


def test_main_says_a_full_run_is_pending_while_it_is_unknown(repo):
    run_cli(repo, "init")
    run_cli(repo, "config", "gate.unit_tests.command", "pytest -q")
    head = _git(repo, "rev-parse", "HEAD")
    D.Store(repo / ".ddflow" / "local" / "deferred.json").add(D.Request("T1", head, 1.0))
    cfg = Config.load(repo)
    state = MW.current(repo, cfg, _load(repo, "")[2])
    assert state.state == MW.UNKNOWN
    assert "full run pending" in state.line()


def test_main_unknown_without_a_pending_run_says_nothing_of_one(repo):
    run_cli(repo, "init")
    state = MW.current(repo, Config.load(repo), _load(repo, "")[2])
    assert "full run pending" not in state.line()


def test_the_scope_of_unit_tests_after_a_deferred_partial_ci_is_deferred():
    from ddflow.core.model import GateRecord, Item
    from ddflow.services import testscope as TSC

    it = Item(id="T1", kind="task", title="t")
    it.gates["ci"] = GateRecord(
        gate="ci", outcome="partial", evidence={"ci_scope": {"scope": "selected", "deferred": True}}
    )
    assert TSC.awaits_run(_cfg_with(full_suite_interval_s=60), it)
    assert not TSC.awaits_run(_cfg_with(full_suite_interval_s=0), it)


def test_a_whole_suite_unit_tests_scope_is_left_to_the_run_after_a_deferred_ci(monkeypatch):
    from ddflow.core.model import GateRecord, Item
    from ddflow.services import testscope as TSC

    monkeypatch.setattr(TSC, "_unit_tests_scope", lambda *a: TSC.Scope("full", "a hub"))
    monkeypatch.setattr(TSC, "_ci_partial_here", lambda it, tree: True)
    it = Item(id="T1", kind="task", title="t")
    it.gates["ci"] = GateRecord(
        gate="ci", outcome="partial", evidence={"ci_scope": {"scope": "selected", "deferred": True}}
    )
    on = NS(ci=NS(full_suite_interval_s=60), gates=NS(unit_tests_scope="selected"))
    got = TSC.unit_tests_scope(on, None, it, "pytest", None)
    assert got.scope == "deferred" and "scheduled run" in got.why
    off = NS(ci=NS(full_suite_interval_s=0), gates=NS(unit_tests_scope="selected"))
    assert TSC.unit_tests_scope(off, None, it, "pytest", None).scope == "full"
    forced = NS(ci=NS(full_suite_interval_s=60), gates=NS(unit_tests_scope="full"))
    assert TSC.unit_tests_scope(forced, None, it, "pytest", None).scope == "full"
    it.kind = "phase"
    assert TSC.unit_tests_scope(on, None, it, "pytest", None).scope == "full"


def test_a_lost_request_after_a_merge_is_said_not_silent(repo, monkeypatch):
    from ddflow.adapters.fsio import LockTimeout
    from ddflow.services.ci import deferred_run as DR

    run_cli(repo, "init")
    run_cli(repo, "config", "gate.unit_tests.command", "pytest -q")
    cfg = Config.load(repo)

    def busy(self, request):
        raise LockTimeout(repo / "x.lock", 1.0)

    monkeypatch.setattr(D.Store, "add", busy)
    said: list[str] = []
    DR.tick_after_merge(repo, cfg, "T1", "a" * 40, 1.0, said.append)
    assert any("NOT recorded" in line and "ddflow ci deferred" in line for line in said), said
    assert DR.request_after_merge(repo, cfg, "T1", "a" * 40, 1.0) is False  # still never raises


def test_the_run_budget_is_the_claim_deadline(repo):
    from ddflow.services.ci import deferred_run as DR

    on = _cfg_with(timeout_s=900)
    assert DR.budget_s(on) == 900 == int(DR._deadline_s(on))
    unlimited = _cfg_with(timeout_s=0, full_suite_max_wait_s=7200)
    assert DR.budget_s(unlimited) == 7200 == int(DR._deadline_s(unlimited))


def test_an_unreadable_store_is_said_not_read_as_nothing_pending(repo):
    run_cli(repo, "init")
    store = repo / ".ddflow" / "local" / "deferred.json"
    store.parent.mkdir(parents=True, exist_ok=True)
    store.mkdir()  # reading it raises an OSError that is no damage of the content
    state = MW.current(repo, Config.load(repo), _load(repo, "")[2])
    assert state.state == MW.UNKNOWN
    assert "cannot be read" in state.line()


def test_the_scheduled_run_is_unavailable_when_the_head_config_ignores_tests(repo, monkeypatch):
    from ddflow.api import cirun
    from ddflow.services.gates import runner as GR

    run_cli(repo, "init")
    run_cli(repo, "config", "gate.unit_tests.command", "pytest -q")
    head = _git(repo, "rev-parse", "HEAD")
    D.Store(repo / ".ddflow" / "local" / "deferred.json").add(D.Request("T1", head, 1.0))
    ran: list[str] = []
    monkeypatch.setattr(cirun, "_ignores_paths", lambda gate, tree, runner: True)
    monkeypatch.setattr(GR, "run_command_gate", lambda *a, **k: ran.append("x") or ("passed", {}))
    out = cirun.deferred(repo, run=True)
    assert not ran and out.exit != 0  # nothing ran, so nothing was settled as passed
    assert [r.item for r in D.Store(repo / ".ddflow" / "local" / "deferred.json").requests()] == [
        "T1"
    ]


def test_a_measured_pass_with_no_output_at_all_is_not_a_green_record_for_a_declared_runner(repo):

    class Silent:
        def ran_nothing(self, text):
            return text == ""  # a declared runner reads no output as no test evidence

    def run(gdef, where=None):
        return "passed", {"summary": [], "tail": "", "exit": 0}

    import ddflow.services.baseline_measure as bm

    orig = bm.TRN.resolve
    bm.TRN.resolve = lambda *a, **k: Silent()
    try:
        got = BM.measure_on(
            repo, _git(repo, "rev-parse", "HEAD"), GateDef(id="unit_tests", command="x"), run
        )
    finally:
        bm.TRN.resolve = orig
    assert got.complete is False


def test_a_row_with_no_finite_time_is_dropped_and_nothing_raises(repo):
    run_cli(repo, "init")
    store = repo / ".ddflow" / "local" / "deferred.json"
    store.parent.mkdir(parents=True, exist_ok=True)
    store.write_text('{"requests": [{"item": "T1", "sha": "a", "at": "nan"}]}', "utf-8")
    assert D.Store(store).requests() == []  # a damaged row is no request
    state = MW.current(repo, Config.load(repo), _load(repo, "")[2])
    assert state.state == MW.UNKNOWN and "full run pending" not in state.line()
    from ddflow.api import cirun

    assert cirun.deferred(repo, run=False).exit != 1  # `ci deferred` does not raise either


def test_a_measured_pass_with_no_output_is_incomplete_for_the_real_pytest_runner(repo):
    def run(gdef, where=None):
        return "passed", {"summary": [], "tail": "", "exit": 0}

    got = BM.measure_on(
        repo, _git(repo, "rev-parse", "HEAD"), GateDef(id="unit_tests", command="pytest -q"), run
    )
    assert got.complete is False


def test_only_a_ci_that_ran_becomes_a_deferred_partial_for_a_red_proof():
    from ddflow.api.lifecycle.merge import _red_proof_deferred
    from ddflow.core.model import GateRecord, Item

    proof = NS(result="deferred")
    for outcome, expected in (
        ("passed", True),
        ("partial", True),
        ("unavailable", False),
        ("skipped", False),
    ):
        it = Item(id="T1", kind="task", title="t")
        it.gates["ci"] = GateRecord(gate="ci", outcome=outcome)
        assert _red_proof_deferred(it, proof) is expected, outcome
    assert _red_proof_deferred(Item(id="T1", kind="task", title="t"), proof) is False  # no ci
    assert _red_proof_deferred(it, NS(result="passed")) is False


def test_a_scheduled_run_that_passed_with_no_output_settles_nothing():
    from ddflow.services import testrunner as TRN

    runner = TRN.resolve("pytest -q", None, None)
    reqs = [D.Request("T1", "a" * 40, 1.0)]
    verdict = D.run_full(
        command="pytest -q",
        env={},
        requests=reqs,
        runner=runner,
        execute=lambda cmd, env: ("passed", {}, ""),
        search=lambda failing: None,
    )
    assert verdict.state == D.UNAVAILABLE and "no test" in verdict.why


def test_the_scheduled_run_reports_an_unreadable_store_as_could_not_run(repo):
    from ddflow.api import cirun

    run_cli(repo, "init")
    store = repo / ".ddflow" / "local" / "deferred.json"
    store.parent.mkdir(parents=True, exist_ok=True)
    store.mkdir()
    out = cirun.deferred(repo, run=True)
    assert out.exit == 2 and "cannot be read" in out.reason


def test_a_lock_timeout_while_rebuilding_is_could_not_run_too(repo, monkeypatch):
    from ddflow.adapters.fsio import LockTimeout
    from ddflow.api import cirun

    run_cli(repo, "init")

    def busy(*a, **k):
        raise LockTimeout(repo / "x.lock", 1.0)

    monkeypatch.setattr(cirun.DR, "rebuild_if_on", busy)
    out = cirun.deferred(repo, run=True)
    assert out.exit == 2  # a TimeoutError is an OSError: could not run, never an exception


def test_a_forced_unit_tests_run_is_not_left_to_the_scheduled_run(monkeypatch):
    from ddflow.api.gates import _run as GRUN
    from ddflow.services import testscope as TSC

    monkeypatch.setattr(TSC, "unit_tests_scope", lambda *a: TSC.Scope("deferred", "left"))
    gdef = NS(id="unit_tests", command="pytest -q")
    scope, _got, outcome = GRUN._scoped(None, None, None, None, NS(id="T1"), gdef, None, {}, True)
    assert scope.scope == "full" and outcome is None  # forcing asks for the run


def _merged_item_with_skipped_ci(repo, outcome, sha="a" * 40):
    """A merged T1 whose ci did not run (``outcome``), after a red-main proof that deferred."""
    from ddflow.api.lifecycle.merge import _record_red_proof_deferral
    from ddflow.services.gates.defs import load_gates

    _item(repo)
    if outcome != "absent":
        run_cli(repo, "gate", "record", "T1", "ci", "--outcome", outcome, "--reason", "no ci here")
    log, cfg, st = _load(repo, "")
    it = st.items["T1"]
    it.merged_sha = "a" * 40
    _record_red_proof_deferral(
        log, cfg, repo, it, NS(result="deferred", why="cannot narrow"), sha=sha
    )
    assert load_gates(repo, cfg)  # the pipeline is still readable with the extra record
    return _load(repo, "")[2].items["T1"]


@pytest.mark.parametrize("outcome", ["unavailable", "skipped", "absent"])
def test_a_red_proof_deferral_without_a_ci_run_is_rebuilt_from_the_gates(repo, outcome, tmp_path):
    from ddflow.services.ci import deferred_run as DR

    it = _merged_item_with_skipped_ci(repo, outcome)
    it.merged_sha = "a" * 40
    # the ci record is not fabricated
    assert (it.gates["ci"].outcome if "ci" in it.gates else "absent") == outcome
    store = D.Store(tmp_path / "deferred.json")  # the local store was lost
    assert DR.rebuild_from_gates(store, {"T1": it}, now=5.0) == 1
    assert [r.item for r in store.requests()] == ["T1"]


def test_a_settled_red_proof_deferral_is_not_rebuilt(repo, tmp_path):
    from ddflow.core.model import GateRecord
    from ddflow.services.ci import deferred_run as DR

    it = _merged_item_with_skipped_ci(repo, "unavailable")
    it.merged_sha = "a" * 40
    it.gates["ci"] = GateRecord(
        gate="ci", outcome="passed", at="9999-01-01T00:00:00Z",
        evidence={"ci_scope": {"scope": "deferred-run", "sha": "a" * 40}},
    )  # fmt: skip
    store = D.Store(tmp_path / "deferred.json")
    assert DR.rebuild_from_gates(store, {"T1": it}, now=5.0) == 0


def test_a_settlement_older_than_the_red_proof_record_does_not_settle_it(repo, tmp_path):
    from ddflow.core.model import GateRecord
    from ddflow.services.ci import deferred_run as DR

    it = _merged_item_with_skipped_ci(repo, "unavailable")
    it.merged_sha = "a" * 40
    it.gates["ci"] = GateRecord(
        gate="ci", outcome="passed", at="2000-01-01T00:00:00Z",
        evidence={"ci_scope": {"scope": "deferred-run"}},
    )  # fmt: skip
    store = D.Store(tmp_path / "deferred.json")
    assert DR.rebuild_from_gates(store, {"T1": it}, now=5.0) == 1  # a re-landing awaits again


def test_settlement_times_compare_as_times_not_as_text():
    from ddflow.services.gates.deferred_outcome import _not_before

    assert _not_before("2026-01-01T00:00:01Z", "2026-01-01T00:00:00.500000Z")
    assert not _not_before("2026-01-01T00:00:00Z", "2026-01-01T00:00:00.500000Z")


def test_settlement_times_of_mixed_spelling_and_damage_are_safe():
    from ddflow.services.gates.deferred_outcome import _not_before

    assert not _not_before("2026-01-01T00:00:00Z", "2026-01-01T00:00:00.500000")  # naive = UTC
    assert not _not_before("2026-01-01T00:00:00z", "2026-01-01T00:00:00.500000z")
    assert _not_before("2026-01-01T00:00:01+00:00", "2026-01-01T00:00:00.500000")
    assert not _not_before("garbage", "2026-01-01T00:00:00Z")  # unreadable: not settled
    assert not _not_before("", "")  # two absent times are no evidence of order


def _settled_by(repo, ci_sha, at):
    from ddflow.core.model import GateRecord

    it = _merged_item_with_skipped_ci(repo, "unavailable", sha="b" * 40)
    it.merged_sha = "b" * 40
    scope = {"scope": "deferred-run"} | ({"sha": ci_sha} if ci_sha else {})
    it.gates["ci"] = GateRecord(gate="ci", outcome="passed", at=at, evidence={"ci_scope": scope})
    return it


def test_a_settlement_of_another_landing_does_not_settle_the_red_proof_record(repo, tmp_path):
    from ddflow.services.ci import deferred_run as DR

    later = "9999-01-01T00:00:00Z"  # later in time, yet for the earlier landing
    it = _settled_by(repo, "a" * 40, later)
    assert DR.rebuild_from_gates(D.Store(tmp_path / "d.json"), {"T1": it}, now=5.0) == 1


def test_a_settlement_of_the_same_landing_settles_it_whatever_the_clock(repo, tmp_path):
    from ddflow.services.ci import deferred_run as DR

    it = _settled_by(repo, "b" * 40, "2000-01-01T00:00:00Z")  # even an earlier time
    assert DR.rebuild_from_gates(D.Store(tmp_path / "d.json"), {"T1": it}, now=5.0) == 0


def test_a_failed_deferral_record_write_is_said(repo, monkeypatch):
    from ddflow.api.lifecycle import merge_notes as MN

    _item(repo)
    log, cfg, st = _load(repo, "")

    def boom(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(MN.GM, "record_measured", boom)
    said: list[str] = []
    MN._record_red_proof_deferral(
        log,
        cfg,
        repo,
        st.items["T1"],
        NS(result="deferred", why="w"),
        sha="c" * 40,
        say=said.append,
    )
    assert any("disk full" in line and "deferred" in line for line in said), said


def test_a_run_that_names_no_landing_does_not_settle_a_record_that_does(repo, tmp_path):
    from ddflow.services.ci import deferred_run as DR

    it = _settled_by(repo, "", "9999-01-01T00:00:00Z")  # a later run, naming no sha
    assert DR.rebuild_from_gates(D.Store(tmp_path / "d.json"), {"T1": it}, now=5.0) == 1


def test_a_sink_that_cannot_be_written_to_does_not_break_the_merge(repo, monkeypatch):
    from ddflow.api.lifecycle import merge_notes as MN

    _item(repo)
    log, cfg, st = _load(repo, "")
    monkeypatch.setattr(
        MN.GM, "record_measured", lambda *a, **k: (_ for _ in ()).throw(OSError("x"))
    )

    def broken(_line):
        raise RuntimeError("sink gone")

    MN._record_red_proof_deferral(
        log, cfg, repo, st.items["T1"], NS(result="deferred", why="w"), sha="c" * 40, say=broken
    )


def test_the_settled_ci_scope_names_the_requests_sha_not_the_items_current_one(repo):
    from ddflow.api import cirun

    _item(repo)  # T1 is not merged: no merged_sha of its own to stamp
    cirun.record_deferred_outcome(repo, "T1", D.PASSED, NS(why="ok", failing=[]), sha="d" * 40)
    assert _ci(repo).evidence["ci_scope"]["sha"] == "d" * 40


def test_the_requests_sha_wins_over_a_later_landing_of_the_item(repo, monkeypatch):
    from ddflow.api import cirun

    _item(repo)
    real = cirun._load

    def relanded(*a, **k):
        out = real(*a, **k)
        out[2].items["T1"].merged_sha = "e" * 40  # the item re-landed while the run was going
        return out

    monkeypatch.setattr(cirun, "_load", relanded)
    cirun.record_deferred_outcome(repo, "T1", D.PASSED, NS(why="ok", failing=[]), sha="d" * 40)
    monkeypatch.undo()
    assert _ci(repo).evidence["ci_scope"]["sha"] == "d" * 40
