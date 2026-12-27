"""D-skip-at-round-cap-default: the standing rule `skip_exhausted_rounds_triaged` answers an
agent's skip of a failed review gate ONLY when ddflow itself verifies every condition -- the
review budget is spent (rounds used == [review].max_rounds), no finding of the latest round is
untriaged, every confirmed finding is fixed (a later delta round, or a fix commit on the item's
branch with a named test and a passing unit_tests gate) or filed as live work, no HIGH or
critical confirmed finding is left unfixed, and the agent gave a reason. Any condition that
fails leaves the request pending for a person. It ships ON in the packaged defaults, and an
explicit project setting wins."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from approvals_policy_support import _a_person_fixture, open_window  # noqa: F401
from conftest import run_cli

from ddflow.config import Config
from ddflow.core.handlers.asks import asks_of
from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.services.approvals import consume as C
from ddflow.services.approvals import gate_skip as GS
from ddflow.services.approvals import policy as PO
from ddflow.services.gates import failed_review as GO
from ddflow.services.gates import review_debt as RD

RULE = "skip_exhausted_rounds_triaged"
GATE = "critic"
REASON = "2 of 2 rounds used; 0 untriaged; 2 refuted"


def _state(repo):
    return fold(EventLog(repo, "bot").read_all(), strict=False)


def _finding(n: int, severity: str = "MEDIUM") -> dict:
    return {
        "digest": f"d{n:04d}",
        "title": f"finding {n}",
        "severity": severity,
        "location": f"a.py:{n}",
    }


def _round(log, findings, kind="full", outcome="failed"):
    log.append(
        f"gate.{outcome}",
        "T1",
        {
            "gate": GATE,
            "reason": "review found issues",
            "evidence": {
                "review_kind": kind,
                "status": "REVIEWED",
                "reviewed_head": "h" * 40,
                "chunk_findings": list(findings),
            },
        },
    )


def _triage(log, f, verdict, probe="tests/test_x.py::test_x shows it"):
    log.append(
        "review.triaged",
        "T1",
        {
            "gate": GATE,
            "digest": f["digest"],
            "verdict": verdict,
            "probe": probe,
            "finding": 1,
            "severity": f["severity"],
            "title": f["title"],
        },
    )


@pytest.fixture(name="proj")
def _proj_fixture(repo):
    assert run_cli(repo, "init")[0] == 0
    assert run_cli(repo, "task", "add", "T1", "--title", "T1 fixture", "--globs", "t.py")[0] == 0
    open_window(repo)
    return repo


def _cfg(repo=None, *, rounds: int = 2, policy=(RULE,)) -> Config:
    cfg = Config.load(repo) if repo is not None else Config()
    cfg.review.max_rounds = rounds
    cfg.approvals.policy = list(policy)
    cfg.approvals.policy_max_uses = 1
    return cfg


def _passed(log, gate: str, head: str) -> None:
    """A recorded pass of ``gate`` that ran at ``head`` (its `ran_in` evidence)."""
    log.append(
        "gate.passed",
        "T1",
        {"gate": gate, "reason": "suite green", "evidence": {"ran_in": {"head": head}}},
    )


def _git(tree, *args) -> str:
    return subprocess.run(
        ["git", "-C", str(tree), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def _two_refuted_rounds(repo, findings=None):
    log = EventLog(repo, "reviewer")
    found = findings or [_finding(1), _finding(2)]
    _round(log, found)
    _round(log, found)
    for f in found:
        _triage(log, f, "refuted")
    return log, found


def _gate(repo, cfg, *, reason=REASON, outcome="skipped"):
    log = EventLog(repo, "bot")
    it = _state(repo).items["T1"]
    why = GO.unresolved_review_failure(it, GATE)
    canon = GS.canon_for(it, GATE, "T1", why, log.agent_id, outcome)
    return C.operator_gate(log, cfg, canon, reason=reason)


def test_the_rule_is_registered_for_the_review_skip_verb():
    rule = PO.RULES[RULE]
    assert rule.verb == "gate.skip.failed_review"


def test_the_rule_ships_on_in_the_packaged_defaults():
    assert RULE in Config().approvals.policy


def test_an_explicit_project_setting_wins_over_the_shipped_default(proj):
    cfgfile = proj / ".ddflow" / "config.toml"
    cfgfile.write_text(cfgfile.read_text() + '\n[approvals]\npolicy = ["skip_after_unavailable"]\n')
    assert RULE not in Config.load(proj).approvals.policy


def test_every_condition_met_auto_approves_exactly_once_and_notifies(proj):
    _two_refuted_rounds(proj)
    cfg = _cfg()
    got = _gate(proj, cfg)
    assert got.ok, got.message
    assert got.stamp["via"] == "policy" and got.stamp["policy"] == RULE
    row = asks_of(_state(proj))[got.ask_id]
    assert row["answered_by"] == f"policy:{RULE}" and row["human"] is False
    assert row["notify"], row  # the operator is always told
    again = _gate(proj, cfg)
    assert not again.ok  # policy_max_uses = 1: a person is asked


def test_rounds_short_of_the_cap_leave_it_to_a_person(proj):
    _two_refuted_rounds(proj)
    assert not _gate(proj, _cfg(rounds=3)).ok


def test_rounds_past_the_cap_leave_it_to_a_person(proj):
    """Rounds past the cap were a person's extension (D-review-rounds-4-r2): the verified
    case is exactly rounds used == max_rounds."""
    _two_refuted_rounds(proj)
    assert not _gate(proj, _cfg(rounds=1)).ok


def test_an_unlimited_budget_is_never_exhausted(proj):
    _two_refuted_rounds(proj)
    assert not _gate(proj, _cfg(rounds=0)).ok


def test_an_untriaged_finding_leaves_it_to_a_person(proj):
    log = EventLog(proj, "reviewer")
    found = [_finding(1), _finding(2)]
    _round(log, found)
    _round(log, found)
    _triage(log, found[0], "refuted")
    assert not _gate(proj, _cfg()).ok


def test_a_confirmed_finding_neither_fixed_nor_filed_leaves_it_to_a_person(proj):
    log = EventLog(proj, "reviewer")
    found = [_finding(1), _finding(2)]
    _round(log, found)
    _round(log, found)
    _triage(log, found[0], "refuted")
    _triage(log, found[1], "confirmed", probe="it is real")
    assert not _gate(proj, _cfg()).ok


def test_a_confirmed_finding_filed_as_live_work_is_answered(proj):
    assert run_cli(proj, "task", "add", "FOLLOW1", "--title", "follow up", "--globs", "f.py",
                   "--new")[0] == 0  # fmt: skip
    log = EventLog(proj, "reviewer")
    found = [_finding(1), _finding(2)]
    _round(log, found)
    _round(log, found)
    _triage(log, found[0], "refuted")
    _triage(log, found[1], "confirmed", probe="filed as FOLLOW1")
    assert _gate(proj, _cfg()).ok


def test_a_high_finding_only_filed_is_unresolved(proj):
    assert run_cli(proj, "task", "add", "FOLLOW1", "--title", "follow up", "--globs", "f.py",
                   "--new")[0] == 0  # fmt: skip
    log = EventLog(proj, "reviewer")
    found = [_finding(1), _finding(2, "HIGH")]
    _round(log, found)
    _round(log, found)
    _triage(log, found[0], "refuted")
    _triage(log, found[1], "confirmed", probe="filed as FOLLOW1")
    assert not _gate(proj, _cfg()).ok


def test_a_finding_that_escalates_to_high_in_a_later_round_counts_as_high(proj):
    """The same finding raised MEDIUM in round 1 and HIGH at the cap is HIGH: an earlier,
    milder record never masks the escalation, so filing it is not enough."""
    assert run_cli(proj, "task", "add", "FOLLOW1", "--title", "follow up", "--globs", "f.py",
                   "--new")[0] == 0  # fmt: skip
    log = EventLog(proj, "reviewer")
    mild, severe = _finding(1), _finding(1, "HIGH")
    _round(log, [mild])
    _triage(log, mild, "confirmed", probe="filed as FOLLOW1")
    _round(log, [severe])
    assert not _gate(proj, _cfg()).ok


def test_the_unfixed_severities_are_configurable(proj):
    """`[approvals].policy_unfixed_severities` tightens the rule: a filed MEDIUM finding is
    enough by default, not once medium is listed."""
    assert run_cli(proj, "task", "add", "FOLLOW1", "--title", "follow up", "--globs", "f.py",
                   "--new")[0] == 0  # fmt: skip
    log = EventLog(proj, "reviewer")
    found = [_finding(1), _finding(2)]
    _round(log, found)
    _round(log, found)
    _triage(log, found[0], "refuted")
    _triage(log, found[1], "confirmed", probe="filed as FOLLOW1")
    st, cfg = _state(proj), _cfg()
    it = st.items["T1"]
    assert RD.exhausted_rounds_problem(st, cfg, it, GATE, {}, REASON) == ""
    cfg.approvals.policy_unfixed_severities = ["medium"]
    assert "medium finding(s) not fixed" in RD.exhausted_rounds_problem(
        st, cfg, it, GATE, {}, REASON
    )


def test_the_test_gate_is_configurable(proj):
    log, sha = _fixed_by_commit(proj)
    _passed(log, "ci", sha)
    cfg = _cfg(proj)
    assert not _gate(proj, cfg).ok
    cfg.approvals.policy_test_gate = "ci"
    assert _gate(proj, cfg).ok


@pytest.mark.parametrize("severity", ["HIGH", "critical"])
def test_a_severe_finding_fixed_by_a_commit_with_a_passing_test_is_answered(proj, severity):
    log, sha = _fixed_by_commit(proj, severity)
    cfg = _cfg(proj)
    assert not _gate(proj, cfg).ok  # no passing unit_tests on record yet
    _passed(log, "unit_tests", sha)
    assert _gate(proj, cfg).ok


def test_a_pass_that_did_not_run_the_fix_is_no_fix(proj):
    """The pass must have run at a head that contains the fix commit."""
    log, _sha = _fixed_by_commit(proj)
    _passed(log, "unit_tests", _git(proj, "rev-parse", "main"))
    assert not _gate(proj, _cfg(proj)).ok
    _passed(log, "unit_tests", "")  # a pass that names no tested head proves nothing
    assert not _gate(proj, _cfg(proj)).ok


def test_a_commit_named_in_prose_is_no_fix(proj):
    """Only the explicit `fixed in <sha>` form names a fix; a hex word in prose does not."""
    log, sha = _fixed_by_commit(proj)
    _triage(log, _finding(2, "HIGH"), "confirmed",
            probe=f"a regression of {sha[:10]}; still broken, see tests/test_t.py::test_fix")  # fmt: skip
    _passed(log, "unit_tests", sha)
    assert not _gate(proj, _cfg(proj)).ok


@pytest.mark.parametrize("claim", ["not fixed in", "NOT fixed by", "never fixed in",
                                   "not yet fixed in", "isn't fixed by",
                                   "not yet fully fixed in", "the cause was partly fixed in",
                                   "confirmed; hardly anything was fixed in"])  # fmt: skip
def test_a_fix_claim_that_does_not_open_its_clause_is_no_fix(proj, claim):
    """Only a clause that OPENS with `fixed in <sha>` claims a fix: any word before it (a
    negation, a hedge, however many) makes it prose, never a claim."""
    log, sha = _fixed_by_commit(proj)
    _triage(log, _finding(2, "HIGH"), "confirmed",
            probe=f"{claim} {sha[:10]}, tests/test_t.py::test_fix")  # fmt: skip
    _passed(log, "unit_tests", sha)
    assert not _gate(proj, _cfg(proj)).ok


@pytest.mark.parametrize(
    "source",
    [
        "# def test_fix():\n#     assert True\n",
        '"""\ndef test_fix():\n"""\n',
        "def helper():\n    def test_fix():\n        pass\n",
        "class Other:\n    def test_fix(self):\n        pass\n",
        "def test_fix(:\n",
        "def test_fix():\n    pass\n\ntest_fix = None\n",
    ],
    ids=["commented", "docstring", "nested", "other-class", "syntax-error", "rebound"],
)
def test_a_test_only_spelled_in_the_source_is_no_fix(proj, source):
    """The named node must be a real, collectable definition at the tested head -- not a
    comment, a string, a nested helper or a method of a class the node does not name."""
    log, _sha = _fixed_by_commit(proj)
    tree = proj / ".ddflow" / "worktrees" / "T1"
    (tree / "tests" / "test_t.py").write_text(source)
    _git(tree, "commit", "-qam", "only spelled")
    head = _git(tree, "rev-parse", "HEAD")
    _passed(log, "unit_tests", head)
    assert not _gate(proj, _cfg(proj)).ok


def test_a_test_class_shadowed_by_a_later_one_is_no_fix(proj):
    """Python binds the LAST `class TestFix`: a method only the shadowed one had is gone."""
    log, sha = _fixed_by_commit(proj)
    tree = proj / ".ddflow" / "worktrees" / "T1"
    (tree / "tests" / "test_t.py").write_text(
        "class TestFix:\n    def test_fix(self):\n        pass\n\n"
        "class TestFix:\n    def test_other(self):\n        pass\n"
    )
    _git(tree, "commit", "-qam", "shadowed")
    head = _git(tree, "rev-parse", "HEAD")
    _triage(log, _finding(2, "HIGH"), "confirmed",
            probe=f"fixed in {sha[:10]}, tests/test_t.py::TestFix::test_fix")  # fmt: skip
    _passed(log, "unit_tests", head)
    assert not _gate(proj, _cfg(proj)).ok


@pytest.mark.parametrize("opening", ["fixed in {sha}, ", "Refuted the rest; fixed by {sha}: ",
                                     "partly a guess.\nFixed in {sha} with "])  # fmt: skip
def test_a_clause_that_opens_with_the_claim_is_a_fix(proj, opening):
    log, sha = _fixed_by_commit(proj)
    _triage(log, _finding(2, "HIGH"), "confirmed",
            probe=opening.format(sha=sha[:10]) + "tests/test_t.py::test_fix")  # fmt: skip
    _passed(log, "unit_tests", sha)
    assert _gate(proj, _cfg(proj)).ok


def test_a_class_method_and_a_parametrized_async_test_are_found(proj):
    log, sha = _fixed_by_commit(proj)
    tree = proj / ".ddflow" / "worktrees" / "T1"
    (tree / "tests" / "test_t.py").write_text(
        "class TestFix:\n    def test_fix(self):\n        pass\n\n"
        "async def test_async(x):\n    pass\n"
    )
    _git(tree, "commit", "-qam", "class and async")
    head = _git(tree, "rev-parse", "HEAD")
    _triage(log, _finding(2, "HIGH"), "confirmed",
            probe=f"fixed in {sha[:10]}, tests/test_t.py::TestFix::test_fix and "
                  "tests/test_t.py::test_async[1]")  # fmt: skip
    _passed(log, "unit_tests", head)
    assert _gate(proj, _cfg(proj)).ok


def test_a_test_the_head_does_not_define_is_no_fix(proj):
    log, sha = _fixed_by_commit(proj)
    _triage(log, _finding(2, "HIGH"), "confirmed",
            probe=f"fixed in {sha[:10]}, tests/test_t.py::test_nope")  # fmt: skip
    _passed(log, "unit_tests", sha)
    assert not _gate(proj, _cfg(proj)).ok


def test_a_commit_the_base_already_had_is_no_fix(proj):
    """The base's own commit is an ancestor of every head: naming it proves no fix."""
    log, sha = _fixed_by_commit(proj)
    base = _git(proj, "rev-parse", "main")
    _triage(log, _finding(2, "HIGH"), "confirmed",
            probe=f"fixed in {base[:10]}, tests/test_t.py::test_fix")  # fmt: skip
    _passed(log, "unit_tests", sha)
    assert not _gate(proj, _cfg(proj)).ok


def test_an_earlier_rounds_untriaged_finding_still_counts(proj):
    """A finding round 1 raised, nobody triaged, and round 2 (a delta of other code) did not
    re-check, is still untriaged."""
    log = EventLog(proj, "reviewer")
    f1, f2 = _finding(1), _finding(2)
    _round(log, [f1, f2])
    _triage(log, f2, "refuted")
    _round(log, [f2], kind="delta")
    assert not _gate(proj, _cfg()).ok


def test_an_earlier_round_whose_findings_cannot_be_read_back_fails_closed(proj):
    log = EventLog(proj, "reviewer")
    _round(log, [{"title": "no digest"}])
    f2 = _finding(2)
    _round(log, [f2])
    _triage(log, f2, "refuted")
    assert not _gate(proj, _cfg()).ok


@pytest.mark.parametrize("payload", [None, "missing"])
def test_an_earlier_failed_round_with_no_findings_payload_fails_closed(proj, payload):
    """A failed review round whose findings are null or absent hid what it found: nothing of
    it may be assumed settled, whatever the later rounds say."""
    log = EventLog(proj, "reviewer")
    ev = {"review_kind": "full", "status": "REVIEWED", "reviewed_head": "h" * 40}
    if payload is None:
        ev["chunk_findings"] = None
    log.append("gate.failed", "T1", {"gate": GATE, "reason": "found issues", "evidence": ev})
    f2 = _finding(2)
    _round(log, [f2])
    _triage(log, f2, "refuted")
    assert not _gate(proj, _cfg()).ok


def test_an_unavailable_review_run_holds_nothing_back(proj):
    """An outage carries no findings of its own: it is not an unreadable round."""
    log = EventLog(proj, "reviewer")
    log.append("gate.unavailable", "T1", {"gate": GATE, "reason": "reviewer down",
                                          "evidence": {"review_kind": "full"}})  # fmt: skip
    log, _found = _two_refuted_rounds(proj)
    assert _gate(proj, _cfg()).ok


def test_a_hand_recorded_failure_after_the_settled_rounds_leaves_it_to_a_person(proj):
    """The settled rounds answer THEIR failure, never a newer hand-recorded one whose cause
    no review numbered."""
    _two_refuted_rounds(proj)
    EventLog(proj, "bot").append("gate.failed", "T1", {"gate": GATE, "reason": "new problem"})
    assert not _gate(proj, _cfg()).ok
    it = _state(proj).items["T1"]
    assert "not a review round" in RD.exhausted_rounds_problem(_state(proj), _cfg(), it, GATE,
                                                               {}, REASON)  # fmt: skip


@pytest.mark.parametrize("close", ["item.completed", "item.abandoned"])
def test_a_finding_filed_as_finished_work_is_not_filed(proj, close):
    """`filed as X` counts only while X is live: a finished follow-up tracks nothing."""
    assert run_cli(proj, "task", "add", "FOLLOW1", "--title", "follow up", "--globs", "f.py",
                   "--new")[0] == 0  # fmt: skip
    log = EventLog(proj, "reviewer")
    found = [_finding(1), _finding(2)]
    _round(log, found)
    _round(log, found)
    _triage(log, found[0], "refuted")
    _triage(log, found[1], "confirmed", probe="filed as FOLLOW1")
    log.append(close, "FOLLOW1", {"sha": "0" * 40} if close == "item.completed" else {})
    assert not _gate(proj, _cfg()).ok


def test_a_fix_commit_git_does_not_know_is_no_fix(proj):
    assert run_cli(proj, "claim", "T1", agent="bot")[0] == 0
    head = _git(proj / ".ddflow" / "worktrees" / "T1", "rev-parse", "HEAD")
    log = EventLog(proj, "reviewer")
    found = [_finding(1, "HIGH")]
    _round(log, found)
    _round(log, found)
    _triage(log, found[0], "confirmed", probe="fixed in deadbeefcafe, tests/test_t.py::test_fix")
    _passed(log, "unit_tests", head)
    assert not _gate(proj, _cfg(proj)).ok


def test_a_confirmed_finding_a_later_delta_round_cleared_is_answered(proj):
    log = EventLog(proj, "reviewer")
    f1, f2 = _finding(1, "HIGH"), _finding(2)
    _round(log, [f1, f2])
    _triage(log, f1, "confirmed", probe="tests/test_x.py::test_x fixes it")
    _triage(log, f2, "refuted")
    log.append(
        "gate.failed",
        "T1",
        {
            "gate": GATE,
            "reason": "delta",
            "evidence": {
                "review_kind": "delta",
                "status": "REVIEWED",
                "reviewed_head": "i" * 40,
                "delta_raised": [f2["digest"]],
                "chunk_findings": [f2],
            },
        },
    )
    assert _gate(proj, _cfg()).ok


@pytest.mark.parametrize("reason", ["", "   "])
def test_an_empty_reason_leaves_it_to_a_person(proj, reason):
    _two_refuted_rounds(proj)
    assert not _gate(proj, _cfg(), reason=reason).ok


def test_a_hand_recorded_outcome_is_not_a_skip(proj):
    """The rule answers a plain skip (which records `skipped`), never a hand-recorded
    pass or unavailable over the failed review."""
    _two_refuted_rounds(proj)
    assert not _gate(proj, _cfg(), outcome="passed").ok
    assert not _gate(proj, _cfg(), outcome="unavailable").ok


def test_the_rule_steps_aside_when_it_is_not_in_the_policy(proj):
    _two_refuted_rounds(proj)
    assert not _gate(proj, _cfg(policy=())).ok


def test_unreadable_findings_leave_it_to_a_person(proj):
    log = EventLog(proj, "reviewer")
    bad = [{"title": "no digest"}]
    _round(log, bad)
    _round(log, bad)
    assert not _gate(proj, _cfg()).ok


def test_the_problem_names_the_failing_condition(proj):
    _two_refuted_rounds(proj)
    st = _state(proj)
    it = st.items["T1"]
    assert RD.exhausted_rounds_problem(st, _cfg(), it, GATE, {}, REASON) == ""
    assert "rounds" in RD.exhausted_rounds_problem(st, _cfg(rounds=3), it, GATE, {}, REASON)
    assert "reason" in RD.exhausted_rounds_problem(st, _cfg(), it, GATE, {}, "")
    assert "skip" in RD.exhausted_rounds_problem(
        st, _cfg(), it, GATE, {"outcome": "passed"}, REASON
    )


def test_a_failed_round_with_no_numbered_findings_leaves_it_to_a_person(proj):
    _round(EventLog(proj, "reviewer"), [])
    _round(EventLog(proj, "reviewer"), [])
    assert not _gate(proj, _cfg()).ok


def _fixed_by_commit(proj, severity="HIGH"):
    """T1 claimed, a fix committed on its branch, the confirmed finding's probe naming that
    commit (`fixed in <sha>`) and a test: the case a further delta round would clear, past
    the cap. Returns the log and the fix commit."""
    assert run_cli(proj, "claim", "T1", agent="bot")[0] == 0
    tree = proj / ".ddflow" / "worktrees" / "T1"
    (tree / "t.py").write_text("x = 1\n")
    (tree / "tests").mkdir(exist_ok=True)
    (tree / "tests" / "test_t.py").write_text("def test_fix():\n    assert True\n")
    _git(tree, "add", "t.py", "tests/test_t.py")
    _git(tree, "commit", "-qm", "fix")
    sha = _git(tree, "rev-parse", "HEAD")
    log = EventLog(proj, "reviewer")
    found = [_finding(1), _finding(2, severity)]
    _round(log, found)
    _round(log, found)
    _triage(log, found[0], "refuted")
    _triage(log, found[1], "confirmed", probe=f"fixed in {sha[:10]}, tests/test_t.py::test_fix")
    return log, sha


def _cap_and_policy(proj) -> None:
    """The project config: an explicit cap of 2 (two rounds are recorded) and only this rule."""
    cfgfile = proj / ".ddflow" / "config.toml"
    cfgfile.write_text(
        cfgfile.read_text() + f'\n[review]\nmax_rounds = 2\n[approvals]\npolicy = ["{RULE}"]\n'
    )


def test_an_agent_skip_at_the_cap_records_skipped_end_to_end(proj):
    """Through the real `gate skip` route: a confirmed finding fixed past the cap (no round
    left to clear it) is the gated case; the agent's skip is recorded SKIPPED (never passed),
    carrying the policy stamp."""
    log, sha = _fixed_by_commit(proj)
    _passed(log, "unit_tests", sha)
    _cap_and_policy(proj)
    code, out, err = run_cli(proj, "gate", "skip", "T1", GATE, "--reason", REASON, agent="bot")
    assert code == 0, (out, err)
    it = _state(proj).items["T1"]
    assert it.gate_outcome(GATE) == "skipped"
    run = [r for r in it.runs_of(GATE) if r.outcome == "skipped"][-1]
    assert run.evidence["approval"]["approved_by"] == f"policy:{RULE}"


def test_without_the_passing_tests_an_agent_skip_is_refused_end_to_end(proj):
    """The same state at the same explicit cap, but no passing test run: a person is asked."""
    _fixed_by_commit(proj)
    _cap_and_policy(proj)
    code, out, err = run_cli(proj, "gate", "skip", "T1", GATE, "--reason", REASON, agent="bot")
    assert code == 3, (out, err)
    assert _state(proj).items["T1"].gate_outcome(GATE) == "failed"
