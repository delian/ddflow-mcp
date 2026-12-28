"""A deferred-covered required gate completes without force and is its own class.

D-deferred-full-suite-2026-12-01 leaves a gate `partial` and awaiting the scheduled whole-suite
run. Completion accepts that without `--force`, names it `deferred_covered` (never `forced`, never
a coverage gap), and keeps every refusal for a gate that is merely partial without the deferral
record.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli

from ddflow.config import Config
from ddflow.core.model import GateRecord, fold
from ddflow.infra.log import EventLog
from ddflow.services import completion as CM


def _verdict(
    repo: Path, evidence: dict, *, outcome="partial", interval=None, knob=False, landed="a" * 40
):
    run_cli(repo, "init")
    run_cli(repo, "task", "add", "T1", "--title", "T1 fixture", "--globs", "a.py")
    if knob:
        run_cli(repo, "config", "gates.unavailable_is_failure", "true")
    st = fold(EventLog(repo, "agent-test").read_all(), strict=False)
    cfg = Config.load(repo)
    if interval is not None:
        cfg.ci.full_suite_interval_s = interval
    st.items["T1"].merged_sha = landed
    st.items["T1"].gates["unit_tests"] = GateRecord(
        gate="unit_tests", outcome=outcome, evidence=evidence
    )
    return CM.verdict(st, cfg, "T1", repo=repo)


def _says_unit_tests_unmet(v) -> bool:
    return any("required gate(s) not passed" in b and "unit_tests" in b for b in v.blockers)


def test_a_deferred_partial_is_its_own_class_not_a_blocker_or_a_gap(repo):
    v = _verdict(repo, {"scope": "deferred"})
    assert v.deferred_covered == ["unit_tests"]
    assert not _says_unit_tests_unmet(v), v.blockers
    assert "unit_tests" not in v.coverage_gaps
    assert "unit_tests" not in v.unmet_gates
    assert any("scheduled whole-suite run" in w for w in v.warnings), v.warnings


def test_an_item_with_no_recorded_landing_is_told_nobody_would_run_its_suite(repo):
    v = _verdict(repo, {"scope": "deferred"}, landed="")
    (said,) = [b for b in v.blockers if "no landing" in b]
    assert "ddflow merge T1" in said and "--force" in said


def test_each_gate_left_without_a_landing_is_told_its_own_way_out():
    from types import SimpleNamespace as NS

    from ddflow.services.completion.deferred_cover import no_landing

    it = NS(id="T1", merged_sha="")
    ci, both = no_landing(it, ["ci"]), no_landing(it, ["ci", "unit_tests"])
    assert "gate run T1 ci --full" in ci and "unit_tests --force" not in ci
    assert "gate run T1 ci --full" in both and "gate run T1 unit_tests --force" in both


def test_a_partial_without_the_deferral_record_still_refuses(repo):
    v = _verdict(repo, {"scope": "selected"})
    assert v.deferred_covered == []
    assert _says_unit_tests_unmet(v), v.blockers
    assert "unit_tests" in v.coverage_gaps


def test_an_unavailable_gate_is_never_deferred_covered(repo):
    v = _verdict(repo, {"scope": "deferred"}, outcome="unavailable")
    assert v.deferred_covered == []
    assert _says_unit_tests_unmet(v), v.blockers


def test_with_the_deferral_off_nothing_covers_it(repo):
    v = _verdict(repo, {"scope": "deferred"}, interval=0)
    assert v.deferred_covered == []
    assert _says_unit_tests_unmet(v), v.blockers


def test_the_coverage_gap_knob_does_not_block_a_covered_gate(repo):
    v = _verdict(repo, {"scope": "deferred"}, knob=True)
    assert v.deferred_covered == ["unit_tests"]
    assert not any("coverage gap blocks" in b for b in v.blockers), v.blockers


def test_the_completion_event_writers_share_one_field_helper(repo):
    v = _verdict(repo, {"scope": "deferred"})
    assert CM.deferred_fields(v) == {"deferred_covered": ["unit_tests"]}
    assert CM.deferred_fields(CM.Verdict(item="T1")) == {}


def test_the_complete_projection_carries_the_class():
    from ddflow.surfaces.declared import lifecycle_cli as L

    assert "deferred_covered" in L.COMPLETE_OPTIONAL
    assert "deferred_covered" not in L.COMPLETE_BODY


def test_the_mcp_payload_keeps_the_class_only_when_present():
    from ddflow.surfaces.declared import lifecycle_cli as L
    from ddflow.surfaces.mcp._core import _optional_keys_for

    # static payload (schema stays an object), the class advertised only as an optional key
    assert "deferred_covered" in _optional_keys_for("complete")
    assert "deferred_covered" not in L.COMPLETE_MCP_PAYLOAD
    assert "deferred_covered" not in _optional_keys_for("claim")


def test_the_real_writer_of_the_deferral_record_yields_the_class(repo):
    """End to end: the gate runner's own writer (`_left_to_the_run`) records the partial, and the
    verdict reads it back from the event log as deferred-covered."""
    from ddflow.api.gates import _run
    from ddflow.services import gates as G
    from ddflow.services import testscope as TSC

    run_cli(repo, "init")
    run_cli(repo, "task", "add", "T1", "--title", "T1 fixture", "--globs", "a.py")
    log = EventLog(repo, "agent-test")
    cfg = Config.load(repo)
    it = fold(log.read_all(), strict=False).items["T1"]
    _run._left_to_the_run(
        log, cfg, repo, it, "unit_tests", repo, TSC.Scope("deferred", "ci left it"),
        G.load_gates(repo, cfg), False,
    )  # fmt: skip
    st = fold(EventLog(repo, "agent-test").read_all(), strict=False)
    assert st.items["T1"].gate_outcome("unit_tests") == "partial"
    v = CM.verdict(st, cfg, "T1", repo=repo)
    assert v.deferred_covered == ["unit_tests"]
    assert not _says_unit_tests_unmet(v), v.blockers
