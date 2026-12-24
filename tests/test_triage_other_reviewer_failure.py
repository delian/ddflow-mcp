"""Refuting an older round's last finding never answers another reviewer's failed verdict
(bug B-triage-passes-other-reviewers-failure).

The sequence seen: a `ddflow review` round fails, a second reviewer's failure is recorded by
hand (`gate record --outcome failed --reviewer-model ...`, no numbered findings), then the last
finding of the first round is refuted. The gate read `passed`, by the reviewer that said Fail."""

from __future__ import annotations

import pytest
from conftest import run_cli
from test_gate_econ_review_refutation import _gate, _setup

import ddflow.api.review as api
from ddflow.config import Config
from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.services import gates as G
from ddflow.services.gates import review_debt as RD

ROUND, OTHER = "gemini-2.5-pro", "kimi-k3"


@pytest.fixture(autouse=True)
def _full_rounds(monkeypatch):
    monkeypatch.setenv("DDFLOW_REVIEW_DELTA_DEFAULT", "0")


def _review(repo, gate="critic"):
    assert api.review(repo, gate=gate, item="T1").data["outcome"] == "failed"


def _hand(repo, outcome="failed", model=OTHER, gate="critic"):
    who = ["--reviewer-model", model] if model else []
    why = ["--evidence", "ran it: clean"] if outcome == "passed" else ["--reason", "it is broken"]
    code, out, err = run_cli(
        repo, "gate", "record", "T1", gate, "--outcome", outcome, *who, *why
    )  # fmt: skip
    assert code == 0, out + err


def _refute(repo, n=1, gate="critic", verdict="refuted", **kw):
    out = api.triage(
        repo, "T1", gate=gate, finding=n, verdict=verdict, probe="`pytest -k probe` ran it", **kw
    )
    assert out.exit == 0, out.reason
    return out


def _state(repo):
    return fold(EventLog(repo).read_all(), strict=False)


def _blockers(repo):
    cfg = Config.load(repo)
    return "\n".join(G.failed_review_blockers(_state(repo), cfg, "T1", G.load_gates(repo, cfg)))


def _assert_held(repo, out, gate="critic"):
    assert out.data["passed_on_refutation"] is False
    text = out.data["text"]
    assert "ON REFUTATION" not in text
    assert f"{gate} stays failed" in text and OTHER in text and "unanswered" in text
    assert f"ddflow gate skip T1 {gate} --reason" in text, "it says what to do next"
    assert _gate(repo, gate).outcome == "failed"


@pytest.mark.parametrize("rounds", [1, 2], ids=["before-the-cap", "after-the-cap"])
def test_a_later_failure_of_another_reviewer_is_not_passed_by_refuting_the_older_round(
    repo, tmp_path, rounds
):
    _setup(repo, tmp_path)
    for _ in range(rounds):
        _review(repo)
    _hand(repo)
    _assert_held(repo, _refute(repo))
    assert "gate.passed" not in [e.kind for e in EventLog(repo).read_all()]


def test_the_unanswered_failure_still_blocks_completion_and_reads_as_blocking(repo, tmp_path):
    _setup(repo, tmp_path)
    _review(repo)
    _hand(repo)
    _refute(repo)
    assert OTHER in _blockers(repo)
    st = _state(repo)
    status = G.status(st, Config.load(repo), "T1", G.load_gates(repo, Config.load(repo)))
    assert "critic" in status.blocked_by and "critic" not in status.answered


def test_an_earlier_failure_of_another_reviewer_survives_a_newer_refuted_round(repo, tmp_path):
    _setup(repo, tmp_path)
    _hand(repo)
    _review(repo)
    _assert_held(repo, _refute(repo))
    assert OTHER in _blockers(repo)


def test_each_reviewers_failure_needs_its_own_answer(repo, tmp_path):
    """Two hand failures, then a full round by the second reviewer: only its own is answered."""
    _setup(repo, tmp_path)
    _hand(repo)
    _hand(repo, model=ROUND)
    _review(repo)
    _assert_held(repo, _refute(repo))
    assert "gate.passed" not in [e.kind for e in EventLog(repo).read_all()]


def test_the_text_names_every_unanswered_reviewer_once(repo, tmp_path):
    _setup(repo, tmp_path)
    _review(repo)
    for model in (OTHER, "deepseek-v4", OTHER):
        _hand(repo, model=model)
    text = _refute(repo).data["text"]
    assert text.count(OTHER) == 1 and text.count("deepseek-v4") == 1


def test_an_outage_recorded_after_the_failure_does_not_hide_it(repo, tmp_path):
    _setup(repo, tmp_path)
    _review(repo)
    _review(repo)
    _hand(repo)
    _hand(repo, "unavailable", model="")
    out = _refute(repo)
    assert out.data["passed_on_refutation"] is False and OTHER in out.data["text"]
    assert _gate(repo).outcome == "unavailable"


def test_the_pass_is_credited_to_the_round_not_to_a_later_hand_record(repo, tmp_path):
    _setup(repo, tmp_path)
    _review(repo)
    _review(repo)
    _hand(repo, "partial")  # no failure, but not the reviewer of the refuted round either
    assert _refute(repo).data["passed_on_refutation"] is True
    rec = _gate(repo)
    assert (rec.outcome, rec.by, rec.evidence["model"]) == ("passed", ROUND, ROUND)


def test_a_hand_record_does_not_lend_its_newer_tree_to_the_older_round(repo, tmp_path):
    _setup(repo, tmp_path)
    _review(repo)
    _review(repo)
    (repo / "x.py").write_text("x = 2  # no reviewer saw this\n")
    _hand(repo, "partial")
    out = _refute(repo)
    assert out.data["passed_on_refutation"] is False
    assert "holds other content now" in out.data["text"]


def test_a_mirrored_gate_is_held_by_its_own_unanswered_failure_only(repo, tmp_path):
    _setup(repo, tmp_path)
    out = api.review(repo, gate="critic,rubber_duck", item="T1")
    assert out.data["outcome"] == "failed", out.reason
    _hand(repo, gate="rubber_duck")
    out = _refute(repo)
    assert out.data["mirrored"] == ["rubber_duck"]
    assert out.data["passed_on_refutation"] is True and _gate(repo).outcome == "passed"
    assert _gate(repo, "rubber_duck").outcome == "failed"
    assert "rubber_duck stays failed" in out.data["text"] and OTHER in out.data["text"]


def test_a_clean_result_of_that_reviewer_answers_its_failure(repo, tmp_path):
    _setup(repo, tmp_path)
    _hand(repo)
    _hand(repo, "passed")
    _review(repo)
    assert _refute(repo).data["passed_on_refutation"] is True
    assert _gate(repo).outcome == "passed"


@pytest.mark.parametrize("model", [ROUND, ""], ids=["same-reviewer", "unnamed"])
def test_a_later_full_round_supersedes_the_reviewers_own_or_an_unnamed_failure(
    repo, tmp_path, model
):
    _setup(repo, tmp_path)
    _hand(repo, model=model)
    _review(repo)
    assert _refute(repo).data["passed_on_refutation"] is True


def test_the_round_cap_skip_rule_sees_an_earlier_unanswered_failure(repo, tmp_path):
    _setup(repo, tmp_path)
    _hand(repo)
    _review(repo)
    _review(repo)
    _refute(repo)
    st, cfg = _state(repo), Config.load(repo)
    why = RD.exhausted_rounds_problem(st, cfg, st.items["T1"], "critic", {}, "all refuted")
    assert OTHER in why


def test_an_unchanged_delta_does_not_release_a_held_pass_over_the_failure(repo, tmp_path):
    """`_unchanged_delta` is the third settle route: same history, same refusal."""
    from ddflow.api.review.triaging_settle import _unchanged_delta

    _setup(repo, tmp_path)
    _hand(repo)
    _review(repo)
    log = EventLog(repo)
    held = {**_gate(repo).evidence, "held_pass": True, "review_kind": "delta"}
    G.record(log, Config.load(repo), "T1", "critic", "failed", reason="held", evidence=held)
    _refute(repo)
    out = _unchanged_delta(
        log, Config.load(repo), _state(repo).items["T1"], "critic", "how", "nothing changed."
    )
    assert out.exit == 3 and OTHER in out.reason
    assert _gate(repo).outcome == "failed"


def test_an_agent_cannot_skip_the_gate_past_the_unanswered_failure(repo, tmp_path):
    """The route the refusal names is a person's: before, the refuted older round "answered" the
    failure and an agent's skip was recorded directly."""
    _setup(repo, tmp_path)
    _review(repo)
    _hand(repo)
    _refute(repo)
    code, out, err = run_cli(
        repo, "gate", "skip", "T1", "critic", "--reason", "a false finding", "--agent", "lane-1"
    )
    assert code == 3 and OTHER in out + err, out + err
    assert _gate(repo).outcome == "failed"


def test_a_masked_reviewer_name_is_never_taken_for_the_same_reviewer():
    from ddflow.core.model import GateRun
    from ddflow.core.records import Item

    masked = {"model": "[REDACTED:name]"}
    full = {**masked, "review_kind": "full", "status": "REVIEWED", "chunk_findings": []}
    it = Item(id="T1", kind="task")
    it.gate_history = [GateRun("critic", "failed", evidence=masked)]
    it.gate_history.append(GateRun("critic", "failed", evidence=full))
    assert G.unanswered_failures(it, "critic") == it.gate_history[:1]
    it.gate_history = it.gate_history[:1] * 9  # nor told apart: the text stays short
    assert G.why_unanswered(it, "critic").count("[REDACTED:name]") == 1


def test_a_wrong_pass_already_on_record_holds_an_open_item(repo, tmp_path):
    """The log the unfixed code wrote: its pass is not rewritten, and it does not complete."""
    _setup(repo, tmp_path)
    _review(repo)
    _hand(repo)
    _refute(repo)
    flag = {"refuted": 1, "confirmed": 0, "rounds": 1, "max_rounds": 2}
    evidence = {**_gate(repo).evidence, "passed_on_refutation": flag}
    cfg, log = Config.load(repo), EventLog(repo)
    G.record(log, cfg, "T1", "critic", "passed", evidence=evidence, by=OTHER)
    assert OTHER in _blockers(repo)
    held = G.status(_state(repo), cfg, "T1", G.load_gates(repo, cfg)).triage["critic"]
    assert "complete holds this gate" in held and OTHER in held
    _hand(repo, "passed")
    assert _blockers(repo) == ""
