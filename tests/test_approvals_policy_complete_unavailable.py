"""The complete_unavailable standing rule and the windowed completion rules (split from test_approvals_policy.py)."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from approvals_policy_support import (  # noqa: F401
    _a_person_fixture,
    _canon,
    _cfg,
    _complete,
    _frozen_clock,
    _only_unavailable_gate,
    _only_unavailable_repo,
    _open_proj_fixture,
    _person_only_baseline_red,
    _person_only_record,
    _record,
    _state,
)
from conftest import run_cli

from ddflow.core.handlers.asks import asks_of
from ddflow.infra.log import EventLog
from ddflow.services.approvals import consume as C
from ddflow.services.approvals import policy as PO
from ddflow.services.approvals.canon import Canon


def test_a_windowed_rule_answers_complete_force_with_its_digest_while_the_window_is_open(
    proj,
    monkeypatch,
):
    _frozen_clock(monkeypatch)
    log = EventLog(proj, "bot")
    _only_unavailable_gate(proj, "unavailable")
    canon = Canon(verb="complete.force", agent="bot", item="T1", target="unit_tests", state="s")
    cfg = _cfg(policy=["complete_unavailable"], policy_max_uses=99)
    got = C.operator_gate(log, cfg, canon)
    assert got.ok and got.stamp["via"] == "policy" and got.stamp["policy"] == "complete_unavailable"
    row = asks_of(_state(proj))[got.ask_id]
    assert row["policy"] is True and row["answered_by"] == "policy:complete_unavailable"
    assert row["digest"] == canon.digest()
    assert PO.window_start(_state(proj), cfg) > 0.0  # the fold persisted the opened window


def test_complete_unavailable_never_auto_answers_a_genuinely_failed_gate(proj):
    """The rule answers only `unavailable`/`partial`. A `unit_tests` that genuinely FAILED is
    never auto-approved: the operator is asked instead of a standing answer `policy:`."""
    _only_unavailable_gate(proj, "failed")
    log = EventLog(proj, "bot")
    cfg = _cfg(policy=["complete_unavailable"], policy_max_uses=99)
    got = C.operator_gate(
        log,
        cfg,
        Canon(
            verb="complete.force",
            agent="bot",
            item="T1",
            target="unit_tests",
            state="unit_tests failed",
        ),
    )
    assert not got.ok and got.ask_id  # a person is asked; a failed gate is never answered


def test_complete_unavailable_blocks_when_a_required_gate_failed(proj):
    """The OVER-FIRE guard and the required-gate check: a required gate recorded `failed`
    blocks even when `target` names only a DIFFERENT gate, and a target naming a
    NON-required gate never answers either."""
    from ddflow.core.records.gates import GateRecord
    from ddflow.core.records.items import Item

    it = Item(
        id="T1",
        kind="task",
        gates={
            "implement": GateRecord(gate="implement", outcome="passed"),
            "unit_tests": GateRecord(gate="unit_tests", outcome="failed"),
            "merge": GateRecord(gate="merge", outcome="unavailable"),
        },
    )
    cfg = _cfg(policy=["complete_unavailable"], policy_max_uses=99)
    assert PO.RULES["complete_unavailable"].when(it, "merge", cfg) is False  # unit_tests failed
    assert PO.RULES["complete_unavailable"].when(it, "lint", cfg) is False  # lint not required


def test_complete_unavailable_never_answers_failing_tests_the_base_could_not_measure():
    """An `unavailable` from the baseline probe sits over tests that DID fail on the branch: the
    tool that could not run is the comparison, not the suite. A person decides that one."""
    from types import SimpleNamespace

    from ddflow.api.lifecycle.complete.approval import _only_unavailable
    from ddflow.core.records.gates import GateRecord
    from ddflow.core.records.items import Item

    v = SimpleNamespace(unmet_gates=["unit_tests"], blockers=["b"], coverage_gaps=["unit_tests"])
    tool = GateRecord(gate="unit_tests", outcome="unavailable")
    blind = GateRecord(
        gate="unit_tests", outcome="unavailable", evidence={"baseline": {"unmeasured": ["t::a"]}}
    )
    assert _only_unavailable(v, Item(id="T1", kind="task", gates={"unit_tests": tool}))
    assert not _only_unavailable(v, Item(id="T1", kind="task", gates={"unit_tests": blind}))


def test_complete_unavailable_never_answers_a_person_only_baseline_red_partial():
    """B-complete-self-approves-over-person-only-partial: a `partial` is a coverage gap the
    standing `complete_unavailable` rule answers; but a MEASURED baseline-red partial whose
    `baseline.auto.accepted` is False (its failing tests sit in a file the item changed or
    reaches) is a person's call -- `gate_accept.next_step` names only `ddflow approve` -- and
    must not be auto-answered."""
    from types import SimpleNamespace

    from ddflow.api.lifecycle.complete.approval import _only_unavailable
    from ddflow.core.records.gates import GateRecord
    from ddflow.core.records.items import Item

    v = SimpleNamespace(unmet_gates=["unit_tests"], blockers=["b"], coverage_gaps=["unit_tests"])
    coverage = GateRecord(gate="unit_tests", outcome="partial")
    person_only = GateRecord(
        gate="unit_tests",
        outcome="partial",
        evidence={
            "baseline": {
                "red": True,
                "auto": {
                    "accepted": False,
                    "why": "failing test file(s) the item changed or reaches: tests/t.py",
                },
            }
        },
    )
    assert _only_unavailable(v, Item(id="T1", kind="task", gates={"unit_tests": coverage}))
    assert not _only_unavailable(v, Item(id="T1", kind="task", gates={"unit_tests": person_only}))


def test_complete_unavailable_predicate_and_site_share_the_person_only_guard():
    """B-complete-self-approves-over-person-only-partial: the rule's OWN predicate
    (`_unavailable_unmet_only`) refuses a person-only baseline-red partial, through the SAME
    `gate_accept.person_only` helper the completion site reads, so they cannot drift apart."""
    from ddflow.core.records.gates import GateRecord
    from ddflow.core.records.items import Item

    cfg = _cfg(policy=["complete_unavailable"], policy_max_uses=99)
    it = Item(
        id="T1",
        kind="task",
        gates={
            "unit_tests": GateRecord(
                gate="unit_tests",
                outcome="partial",
                evidence={"baseline": {"red": True, "auto": {"accepted": False}}},
            ),
            "implement": GateRecord(gate="implement", outcome="passed"),
            "merge": GateRecord(gate="merge", outcome="passed"),
        },
    )
    assert PO.RULES["complete_unavailable"].when(it, "unit_tests", cfg) is False
    # The complementary case at this same boundary: a plain unavailable coverage gap (not
    # person-only) IS answered -- the same predicate returns True there, so it distinguishes
    # the two and cannot be a blanket `lambda *a: False`.
    gap = Item(
        id="T2",
        kind="task",
        gates={
            "unit_tests": GateRecord(gate="unit_tests", outcome="unavailable"),
            "implement": GateRecord(gate="implement", outcome="passed"),
            "merge": GateRecord(gate="merge", outcome="passed"),
        },
    )
    assert PO.RULES["complete_unavailable"].when(gap, "unit_tests", cfg) is True


def test_a_routine_completion_auto_answers_only_an_unavailable_gate_end_to_end(repo):
    _only_unavailable_repo(repo, "unavailable")
    code, out, err = run_cli(repo, "complete", "T1", "--model", "claude-opus-4", agent="bot")
    assert code == 0, (out, err)
    ev = [e for e in EventLog(repo, "bot").read_all() if e.kind == "item.completed"][-1]
    assert ev.data["approval"]["policy"] == "complete_unavailable"
    assert ev.data["forced"] is True and ev.data["overridden"]
    assert ev.data["approval"]["digest"]


def test_a_routine_completion_auto_answers_a_skipped_gate_end_to_end(repo):
    """Bb67dc543b6: a `skipped` required gate (recorded with a reason -- e.g. `unit_tests`
    after a merge removed the worktree) is a coverage gap the standing `complete_unavailable`
    rule answers, exactly like `unavailable`; it must not force an operator `complete.force`."""
    _only_unavailable_repo(repo, "skipped")
    code, out, err = run_cli(repo, "complete", "T1", "--model", "claude-opus-4", agent="bot")
    assert code == 0, (out, err)
    ev = [e for e in EventLog(repo, "bot").read_all() if e.kind == "item.completed"][-1]
    assert ev.data["approval"]["policy"] == "complete_unavailable"
    assert ev.data["forced"] is True and ev.data["overridden"]


def test_the_complete_unavailable_predicate_answers_a_skipped_gate(proj):
    """The rule's own predicate (`_unavailable_unmet_only`) accepts a `skipped` required gate
    the same way the completion site does, so the two cannot drift (Bb67dc543b6)."""
    from ddflow.core.records.gates import GateRecord
    from ddflow.core.records.items import Item

    cfg = _cfg(policy=["complete_unavailable"], policy_max_uses=99)
    it = Item(
        id="T1",
        kind="task",
        gates={
            "unit_tests": GateRecord(
                gate="unit_tests", outcome="skipped", reason="merge removed it"
            ),
            "implement": GateRecord(gate="implement", outcome="passed"),
            "merge": GateRecord(gate="merge", outcome="passed"),
        },
    )
    assert PO.RULES["complete_unavailable"].when(it, "unit_tests", cfg) is True


def test_the_complete_unavailable_predicate_refuses_a_skip_that_masked_a_failure(proj):
    """A `skipped` that replaced a FAILED run is a failure wearing a gap's outcome
    (DX-skip-failed-gate): it must never be auto-answered, even though its latest outcome is
    `skipped` (Bb67dc543b6, roborev)."""
    from ddflow.core.records.gates import GateRecord, GateRun
    from ddflow.core.records.items import Item

    cfg = _cfg(policy=["complete_unavailable"], policy_max_uses=99)
    it = Item(
        id="T1",
        kind="task",
        gates={
            "unit_tests": GateRecord(gate="unit_tests", outcome="skipped", reason="skip"),
            "implement": GateRecord(gate="implement", outcome="passed"),
            "merge": GateRecord(gate="merge", outcome="passed"),
        },
        gate_history=[
            GateRun(gate="unit_tests", outcome="failed"),
            GateRun(gate="unit_tests", outcome="skipped"),
        ],
    )
    assert PO.RULES["complete_unavailable"].when(it, "unit_tests", cfg) is False


def test_a_routine_completion_never_auto_answers_a_failed_gate_end_to_end(repo):
    _only_unavailable_repo(repo, "failed")
    code, out, err = run_cli(repo, "complete", "T1", "--model", "claude-opus-4", agent="bot")
    assert code == 3, (out, err)
    assert _state(repo).items["T1"].state != "done"
