"""Standing rules never answer a person-only baseline-red partial (split from test_approvals_policy.py)."""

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
    _person_only_baseline_red,
    _person_only_record,
    _proj_fixture,
    _record,
    _state,
)
from conftest import run_cli

from ddflow.core.handlers.asks import asks_of
from ddflow.services.approvals import policy as PO


def test_a_routine_completion_never_auto_answers_a_person_only_baseline_red_partial(repo):
    """B-complete-self-approves-over-person-only-partial: a plain `complete` (no --approval)
    over a baseline-red partial whose failing tests are the item's own must refuse and
    surface `ddflow approve`, never silently spend the standing `complete_unavailable` rule."""
    _person_only_baseline_red(repo)
    code, out, err = run_cli(repo, "complete", "T1", "--model", "claude-opus-4", agent="bot")
    assert code == 3, (out, err)
    assert "ddflow approve" in out + err
    assert _state(repo).items["T1"].state != "done"


def test_accept_baseline_red_predicate_refuses_a_person_only_partial():
    """B7657fc26be: `accept_baseline_red` reads the SAME `gate_accept.person_only` helper as
    `complete_unavailable`: a measured baseline-red partial `gate run` did not auto-accept (its
    failing tests are in a file the item changed or reaches, or the knob is off) is a person's
    call and the standing rule must not answer it. A partial `gate run` DID auto-accept
    (D-baseline-red-auto-accept) is unaffected."""
    cfg = _cfg(policy=["accept_baseline_red"], policy_max_uses=99)
    rec = _person_only_record()
    when = PO.RULES["accept_baseline_red"].when
    assert (
        when(rec({"accepted": False, "why": "item reaches tests/t.py"}), "unit_tests", cfg) is False
    )
    assert when(rec(None), "unit_tests", cfg) is False  # measured before the auto path existed
    assert when(rec({"accepted": True, "ids": ["tests/t.py::test_x"]}), "unit_tests", cfg) is True


def test_an_agent_approve_is_not_accepted_by_policy_for_a_person_only_partial(repo, monkeypatch):
    """B7657fc26be end to end: `ddflow approve T1 unit_tests` from an agent shell (harness
    marker, no --agent) over a person-only baseline-red partial, with `accept_baseline_red` on
    and the window open, is NOT accepted by `policy:accept_baseline_red`: it is refused and no
    policy answer is recorded."""
    _person_only_baseline_red(repo)
    cfg_path = repo / ".ddflow" / "config.toml"
    cfg_path.write_text(
        cfg_path.read_text().replace(
            'policy = ["complete_unavailable"]', 'policy = ["accept_baseline_red"]'
        )
    )
    monkeypatch.setenv("CLAUDECODE", "1")
    code, out, err = run_cli(repo, "approve", "T1", "unit_tests", "--note", "agent tries")
    assert code != 0, (out, err)
    assert "ACCEPTED" not in out + err
    answered = [
        r
        for r in asks_of(_state(repo)).values()
        if r["answered_by"] == "policy:accept_baseline_red"
    ]
    assert answered == []


def test_retry_rule_never_answers_a_person_only_partial_predicate():
    """B1bc4733e43: the retry-threshold rule (`auto-after-retries`) spans `approve.partial` and
    `complete.force` but must step aside, through `gate_accept.person_only`, when the target
    names a measured baseline-red partial only a person accepts. A gate `gate run` auto-accepted
    or a plain partial is not person-only and stays answerable."""
    rec = _person_only_record()
    po = rec({"accepted": False, "why": "item reaches tests/t.py"})
    auto = rec({"accepted": True, "ids": ["tests/t.py::test_x"]})
    assert PO.person_only_target(po, "approve.partial", "unit_tests") is True
    assert PO.person_only_target(po, "complete.force", "ci,unit_tests") is True
    assert PO.person_only_target(auto, "approve.partial", "unit_tests") is False
    assert PO.person_only_target(po, "claim.force", "unit_tests") is False


def test_an_agent_filing_approve_twice_is_not_auto_approved_for_a_person_only_partial(
    repo, monkeypatch
):
    """B1bc4733e43 end to end: with `auto_approve_after_retries = 2` and NO window rule, an agent
    shell (CLAUDECODE=1, no --agent) that runs `approve T1 unit_tests` over a person-only
    baseline-red partial stays refused however many times it files; `policy:auto-after-retries`
    never answers it."""
    _person_only_baseline_red(repo)
    cfg_path = repo / ".ddflow" / "config.toml"
    cfg_path.write_text(
        cfg_path.read_text().replace(
            'policy = ["complete_unavailable"]', "policy = []\nauto_approve_after_retries = 2"
        )
    )
    monkeypatch.setenv("CLAUDECODE", "1")
    for _ in range(4):
        code, out, err = run_cli(repo, "approve", "T1", "unit_tests", "--note", "agent retries")
        assert code != 0, (out, err)
        assert "ACCEPTED" not in out + err
    answered = [
        r for r in asks_of(_state(repo)).values() if r["answered_by"] == "policy:auto-after-retries"
    ]
    assert answered == []


def test_a_person_accepted_baseline_red_partial_is_not_refused_for_the_agent_complete(repo):
    """B-complete-self-approves-over-person-only-partial, round-2: once a PERSON accepts the
    measured baseline-red partial (`ddflow approve T1 unit_tests`), the verdict settles that
    gate (`gate_accept.accepted`, completion/rules `_unsettled`), so `gate_accept.person_only`
    is never consulted for it and a plain agent `complete` completes -- NOT the refusal the
    UNACCEPTED case gets. The refusal keys on the unsettled state, not on the person's record
    of it, so an operator's acceptance is honoured."""
    _person_only_baseline_red(repo)
    code, out, err = run_cli(repo, "approve", "T1", "unit_tests", "--note", "accepted the base bug")
    assert code == 0, (out, err)
    assert _state(repo).items["T1"].gate_outcome("unit_tests") == "partial", (
        "acceptance keeps the partial outcome; it does not pass it"
    )
    code, out, err = run_cli(repo, "complete", "T1", "--model", "claude-opus-4", agent="bot")
    assert code == 0, (out, err)
    assert _state(repo).items["T1"].state == "done"
