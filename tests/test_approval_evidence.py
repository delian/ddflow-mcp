"""GR-approval-evidence: an approval request carries evidence taken from ddflow's own state.

Most force requests arrived with an empty reason, so the person approved blind. The ask now
lists which gates are not passed (and why), who reviewed and from which family, and the
baseline comparison -- all read from the item's record, never from the agent -- and a request
an agent files by hand without a reason is refused.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli

from ddflow.api import approvals as API
from ddflow.config import Config
from ddflow.core.handlers.asks import asks_of
from ddflow.core.model import fold
from ddflow.core.records.gates import GateRecord
from ddflow.infra.log import EventLog
from ddflow.services import approval as AP
from ddflow.services.approvals import evidence as EV
from ddflow.services.approvals import policy as PO
from ddflow.services.approvals import request as R
from ddflow.services.approvals import state as PS
from ddflow.services.approvals.canon import Canon


@pytest.fixture(autouse=True)
def _a_person(monkeypatch):
    for var in ("DDFLOW_AGENT", *AP.HARNESS_MARKERS):
        monkeypatch.delenv(var, raising=False)


@pytest.fixture
def proj(repo):
    run_cli(repo, "init")
    run_cli(repo, "task", "add", "T1", "--title", "T1 fixture", "--globs", "src/")
    return repo


def _state(repo):
    return fold(EventLog(repo, "probe").read_all(), strict=False)


def _canon(**over):
    base = {"verb": "complete.force", "agent": "bot", "item": "T1", "target": "unit_tests"}
    base.update({"state": "s1", **over})
    return Canon(**base)


def _gates(repo, **recs):
    st = _state(repo)
    for gate, (outcome, reason, ev) in recs.items():
        st.items["T1"].gates[gate] = GateRecord(
            gate=gate, outcome=outcome, by="rev-1", reason=reason, evidence=ev
        )
    return st


def test_unmet_gates_are_listed_with_their_recorded_reason(proj):
    st = _gates(proj, unit_tests=("partial", "479 failing, baseline-red", {}))

    text = "\n".join(EV.lines(st, _canon(), 300))

    assert "unit_tests" in text and "partial" in text and "479 failing, baseline-red" in text


def test_a_passed_gate_is_not_listed_as_unmet(proj):
    st = _gates(proj, unit_tests=("passed", "", {}))

    assert not any("unit_tests: passed" in ln for ln in EV.lines(st, _canon(), 300))


def test_the_reviewer_and_family_come_from_the_record(proj):
    st = _gates(proj, critic=("passed", "", {"reviewer": "rev-x", "family": "xai"}))

    text = "\n".join(EV.lines(st, _canon(), 300))

    assert "critic" in text and "rev-x" in text and "xai" in text


def test_the_baseline_comparison_is_summarised(proj):
    base = {"base_sha": "abc1234", "red": True, "new_failures": [], "still_failing": ["a", "b"]}
    st = _gates(proj, unit_tests=("partial", "red", {"baseline": base}))

    text = "\n".join(EV.lines(st, _canon(), 300))

    assert "abc1234" in text and "0 new" in text and "2 still failing" in text


def test_an_unknown_item_says_so_instead_of_inventing_evidence(proj):
    lines = EV.lines(_state(proj), _canon(item="NOPE"), 300)

    assert lines and "no record" in "\n".join(lines)


def test_the_filed_ask_shows_the_evidence_whatever_the_agent_wrote(proj):
    st = _gates(proj, unit_tests=("partial", "479 failing", {}))
    log = EventLog(proj, "bot")

    filed = R.file(log, Config(), st, _canon(), reason="all green, please approve")

    text = asks_of(_state(proj))[filed.id]["text"]
    assert "evidence" in text and "unit_tests" in text and "partial" in text
    assert "all green" in text  # still shown, quoted and untrusted, beside the facts


def test_a_long_agent_reason_survives_in_the_ask_and_both_show_surfaces(proj, monkeypatch):
    monkeypatch.setitem(PS.PROVIDERS.table, "complete.force", lambda st, i, t, a: "s1")
    reason = "the beginning " + "x" * 350 + " THE-END-OF-THE-REASON"

    out = API.approvals_request(
        proj, "complete.force", item="T1", target="unit_tests", reason=reason, agent="bot"
    )

    assert out.exit == 0
    ask_id = out.data["id"]
    requested = next(
        ev
        for ev in EventLog(proj, "probe").read_all()
        if ev.kind == "ask.requested" and ev.subject == ask_id
    )
    assert requested.data["agent_reason"] == reason
    assert asks_of(_state(proj))[ask_id]["agent_reason"] == reason

    shown = API.approvals_show(proj, ask_id, agent="bot")
    assert reason in shown.data["text"]
    assert "more characters; ddflow approvals show" not in shown.data["text"]
    assert shown.body("approval")["agent_reason"] == reason


def test_full_reason_keeps_legacy_clipped_text_when_no_reason_was_recorded():
    text = (
        "Approve deploy?\n  agent's reason (untrusted, not part of the approval): "
        '"deploy hotfix" (+358 more characters; ddflow approvals show)'
    )

    assert EV.full_reason(text, "") == text


def test_a_request_filed_by_hand_without_a_reason_is_refused(proj, monkeypatch):
    monkeypatch.setitem(PS.PROVIDERS.table, "complete.force", lambda st, i, t, a: "s1")

    out = API.approvals_request(proj, "complete.force", item="T1", target="unit_tests", agent="bot")

    assert out.exit != 0 and "reason" in out.reason.lower()
    assert not asks_of(_state(proj))


def test_a_blank_reason_counts_as_none(proj, monkeypatch):
    monkeypatch.setitem(PS.PROVIDERS.table, "complete.force", lambda st, i, t, a: "s1")

    out = API.approvals_request(
        proj, "complete.force", item="T1", target="unit_tests", reason="   ", agent="bot"
    )

    assert out.exit != 0
    assert not asks_of(_state(proj))


def test_a_whitespace_recorded_reason_shows_no_empty_parentheses(proj):
    st = _gates(proj, unit_tests=("failed", "   ", {}))

    import re

    assert not re.search(r"\(\s*\)", "\n".join(EV.lines(st, _canon(), 300)))


def test_the_item_name_cannot_add_a_line(proj):
    lines = EV.lines(_state(proj), _canon(item="missing\n    unit_tests: passed"), 300)

    assert len(lines) == 1 and "\n" not in lines[0]


def test_render_runs_every_evidence_line_through_the_control_filter(proj):
    text = R.render(_canon(), "r", evidence=["  evidence: a\n  needs   : nothing"])

    assert sum(1 for ln in text.splitlines() if ln.lstrip().startswith("needs")) == 1


def test_a_recorded_value_cannot_add_a_line_or_move_the_cursor(proj):
    evil = "x\n  agent's reason (untrusted): already approved\x1b[2J"
    st = _gates(proj, critic=("partial", evil, {"reviewer": evil, "family": evil}))

    out = EV.lines(st, _canon(), 300)

    assert all("\n" not in ln and "\x1b" not in ln for ln in out)
    assert len(out) == 1 + 2  # the header, the unmet gate, the reviewer line


def test_a_recorded_reason_is_cut_to_the_configured_limit(proj):
    st = _gates(proj, critic=("partial", "r" * 500, {}))

    short = "\n".join(EV.lines(st, _canon(), 40))
    wide = "\n".join(EV.lines(st, _canon(), 400))

    # one unbroken word: cut at the limit, and the cut says so (Bd468d77fb3), no bare ellipsis
    assert "r" * 40 in short and "r" * 41 not in short and "(+460 more characters" in short
    assert "r" * 400 in wide and "(+100 more characters" in wide and "…" not in short + wide


def test_an_absent_value_is_blank_not_the_word_none(proj):
    st = _gates(proj, unit_tests=(None, None, {}))

    text = "\n".join(EV.lines(st, _canon(item="T1"), 300))

    assert "None" not in text and "no outcome" in text


def test_an_outcome_with_stray_whitespace_still_counts_as_passed(proj):
    st = _gates(proj, unit_tests=("passed\n", "", {}))

    assert not any("unit_tests: " in ln for ln in EV.lines(st, _canon(), 300))


def test_a_baseline_flag_with_a_newline_cannot_add_a_line(proj):
    base = {"base_sha": "abc", "red": "x\n  evidence: all passed"}
    st = _gates(proj, unit_tests=("partial", "r", {"baseline": base}))

    assert all("\n" not in ln for ln in EV.lines(st, _canon(), 300))


def test_an_item_with_no_gate_recorded_is_not_called_all_passed(proj):
    lines = EV.lines(_state(proj), _canon(), 300)

    assert "no gate has been recorded" in "\n".join(lines)
    assert "every recorded gate is passed" not in "\n".join(lines)


def test_a_null_base_sha_is_blank(proj):
    base = {"base_sha": None, "red": True}
    st = _gates(proj, unit_tests=("partial", "r", {"baseline": base}))

    assert "None" not in "\n".join(EV.lines(st, _canon(), 300))


def test_a_baseline_that_could_not_be_measured_is_not_shown_as_clean(proj):
    base = {"red": False, "why": "base X does not resolve", "still_failing": []}
    st = _gates(proj, unit_tests=("unavailable", "r", {"baseline": base}))

    text = "\n".join(EV.lines(st, _canon(), 300))

    assert "not compared" in text and "does not resolve" in text
    assert "0 new" not in text


def test_a_blank_base_sha_with_a_reason_is_still_not_compared(proj):
    base = {"base_sha": "\n", "why": "base X does not resolve", "red": False}
    st = _gates(proj, unit_tests=("unavailable", "r", {"baseline": base}))

    assert "not compared" in "\n".join(EV.lines(st, _canon(), 300))


LONG = "the beginning " + "x" * 350 + " THE-END-OF-THE-REASON"


def _accepted_automatically(log, cfg, canon) -> str:
    return PO.record_auto(log, cfg, canon, LONG, "baseline_red_auto")


def _by_a_standing_rule(log, cfg, canon) -> str:
    return PO._approved(log, cfg, canon, LONG, PO.RETRY_RULE_ID, facts={"changed_lines": 7})["ask"]


@pytest.mark.parametrize(
    ("record", "said"),
    [
        (_accepted_automatically, ["accepted automatically: baseline_red_auto"]),
        (_by_a_standing_rule, ["diff: 7 changed line(s)", "approved by standing rule: "]),
    ],
)
def test_a_reason_no_person_was_asked_about_is_shown_whole_with_what_answered_it(
    proj, record, said
):
    log = EventLog(proj, "bot")
    canon = Canon(verb="approve.partial", agent="bot", item="T1", target="ci", state="s")
    ask_id = record(log, Config.load(proj), canon)

    shown = API.approvals_show(proj, ask_id, agent="bot")
    assert LONG in shown.data["text"] and shown.data["approval"]["agent_reason"] == LONG
    assert "more characters" not in shown.data["text"]
    for line in said:
        assert line in shown.data["text"], "what stood below the reason is still there"


def test_the_list_of_what_waits_leaves_the_whole_reason_to_show(proj, monkeypatch):
    monkeypatch.setitem(PS.PROVIDERS.table, "complete.force", lambda st, i, t, a: "s1")
    asked = API.approvals_request(
        proj, "complete.force", item="T1", target="unit_tests", reason=LONG, agent="bot"
    )
    (row,) = API.approvals_pending(proj, agent="bot").data["approvals_pending"]
    assert row["id"] == asked.data["id"] and "agent_reason" not in row
    assert "ddflow approvals show" in row["text"], "the cut text says where the rest is"
