"""RA-policy-review-delta: the standing rule `review_delta_triaged` (off by default).

An agent whose review rounds are used up may run ONE more round without a person, only inside a
window the operator opened and only when ddflow itself finds that nothing but a small follow-up is
owed: every earlier finding has a verdict, a later commit of the item changed the file of every
confirmed one, the round is a delta from the gate's last review, and every reviewer that may answer
is of another family than the author. It grants a review, never a pass. Each condition is refused on
its own here, through the real `ddflow review` path."""

from __future__ import annotations

import stat
import sys
from pathlib import Path

import pytest
from _templates import installed_project

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from approvals_policy_support import _a_person_fixture, open_window  # noqa: F401
from conftest import run_cli
from helpers import git as _git

import ddflow.api.review as api
from ddflow.adapters import git as GIT
from ddflow.adapters import proc as PROC
from ddflow.config import Config
from ddflow.core.handlers.asks import asks_of
from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.services.approvals import policy as PO
from ddflow.services.approvals import review_delta as RDL
from ddflow.services.approvals import window_choice as WC
from ddflow.services.approvals.canon import Canon
from ddflow.services.gates.rounds import rounds_used

RULE = "review_delta_triaged"
VERB = "review.force"
GATE = "critic"
REFUSED = 3
VERBS = '["complete.force", "claim.force", "review.force"]'


@pytest.fixture(autouse=True)
def _rounds_are_what_the_call_asks_for(monkeypatch):
    monkeypatch.setenv("DDFLOW_REVIEW_DELTA_DEFAULT", "0")


def _setup(
    repo: Path, tmp_path: Path, *, author="anthropic", approvals="", window=True, committed=True
) -> Path:
    """T1 with ONE review round of one ([review].max_rounds = 1) that found x.py:1."""
    seen = tmp_path / "seen.txt"
    cli = tmp_path / "fake-reviewer"
    cli.write_text(
        "#!/bin/sh\nin=$(cat)\n"
        f"printf 'call\\n' >> '{seen}'\n"
        "case \"$in\" in *'+x = 1  # FINDME'*) "
        "printf 'FINDING HIGH x.py:1\\nbad\\n\\nSTATUS: FINDINGS 1\\n';; "
        "*) echo 'STATUS: NO FINDINGS';; esac\n"
    )
    cli.chmod(cli.stat().st_mode | stat.S_IXUSR)
    installed_project(repo)
    approvals = approvals or f'policy = ["{RULE}"]\nstanding_verbs = {VERBS}\npolicy_max_uses = 12'
    (repo / ".ddflow" / "config.toml").write_text(
        "[review]\nmax_rounds = 1\nfix_round_free = false\n"
        f'[agent]\nfamily = "{author}"\n'
        f"[approvals]\n{approvals}\n"
        f'[[reviewer]]\nname = "fake"\nkind = "command"\ncommand = "{cli}"\n'
        'model = "gemini-2.5-pro"\ngates = ["critic", "rubber_duck"]\n'
    )
    run_cli(repo, "task", "add", "T1", "--title", "add files", "--globs", "*.py")
    if window:
        open_window(repo)
    (repo / "tests").mkdir(exist_ok=True)
    (repo / "tests" / "test_x.py").write_text("def test_x():\n    assert True\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "ddflow")
    code, _out, err = run_cli(repo, "claim", "T1", agent="bot")
    assert code == 0, err
    (_tree(repo) / "x.py").write_text("x = 1  # FINDME\n")
    _git(_tree(repo), "add", "x.py")
    if committed:
        _commit(repo, "the change")
    out = api.review(repo, gate=GATE, item="T1")
    assert out.data["outcome"] == "failed", out.reason
    return seen


def _tree(repo: Path) -> Path:
    """T1's own worktree."""
    return repo / _state(repo).items["T1"].worktree


def _commit(repo: Path, message: str) -> str:
    tree = _tree(repo)
    _git(tree, "add", "-A")
    _git(tree, "commit", "-qm", message)
    return GIT.head_commit(tree)


def _state(repo: Path):
    return fold(EventLog(repo, "probe").read_all(), strict=False)


def _triage(repo: Path, verdict="confirmed", probe="tests/test_x.py::test_x fails on it") -> None:
    code, out, err = run_cli(
        repo, "review", "triage", "T1", "--gate", GATE, "--finding", "1", f"--{verdict}",
        "--probe", probe,
    )  # fmt: skip
    assert code == 0, out + err


def _fix(repo: Path, name="x.py", text="x = 2\n") -> str:
    (_tree(repo) / name).write_text(text)
    return _commit(repo, f"fix {name}")


def _force(repo: Path, **over):
    args = {"gate": GATE, "item": "T1", "force": True, "delta": True, "reason": "recheck the fix"}
    return api.review(repo, agent="bot", **{**args, **over})


def _calls(seen: Path) -> int:
    return seen.read_text().count("call")


def _rounds(repo: Path) -> int:
    return rounds_used(_state(repo).items["T1"], GATE)


def _granted(repo: Path) -> list[dict]:
    return [r for r in asks_of(_state(repo)).values() if r["answered_by"] == f"policy:{RULE}"]


def _asks_a_person(repo: Path, seen: Path, because: str = "", **over) -> None:
    """The call is refused, no reviewer was asked, and nothing was granted."""
    calls, granted = _calls(seen), len(_granted(repo))
    out = _force(repo, **over)
    assert out.exit == REFUSED, (out.exit, out.reason)
    assert because in out.reason, out.reason
    assert (_calls(seen), len(_granted(repo))) == (calls, granted)


def _ready(repo: Path, tmp_path: Path, **over) -> Path:
    """Every condition holds."""
    seen = _setup(repo, tmp_path, **over)
    _triage(repo)
    _fix(repo)
    return seen


@pytest.mark.parametrize("first", ["review_delta", "policy"])
def test_either_module_can_be_imported_first(first):
    """The gates import the policy and the rule reads the gates: the circle must not decide."""
    code = f"import ddflow.services.approvals.{first} as m; print(m.__name__)"
    ran = PROC.run(
        [sys.executable, "-c", code],
        cwd=Path(__file__).resolve().parents[1],
        capture_output=True,
        text=True,
    )
    assert ran.returncode == 0, ran.stderr


# --- what it grants ------------------------------------------------------------------------------


def test_every_condition_met_runs_one_delta_round_and_tells_the_operator(repo, tmp_path):
    seen = _ready(repo, tmp_path)
    before = _calls(seen)
    out = _force(repo)
    assert _calls(seen) > before and _rounds(repo) == 2, out.reason
    (row,) = _granted(repo)
    assert row["verb"] == VERB and row["human"] is False and row["used"] == 1
    assert row["notify"], row  # the operator is always told
    run = _state(repo).items["T1"].runs_of(GATE)[-1]
    assert run.evidence["review_kind"] == "delta"
    assert RULE in str(run.evidence) and "operator approval" not in str(run.evidence)
    code, listed, _e = run_cli(repo, "approvals", "log")
    assert code == 0 and f"policy:{RULE}" in listed


def test_it_grants_a_review_never_a_pass(repo, tmp_path):
    """The round's own verdict is the gate's: a delta that finds the defect again fails it."""
    _setup(repo, tmp_path)
    _triage(repo)
    _fix(repo, text="y = 0\nx = 1  # FINDME\nx = 1  # FINDME\n")
    out = _force(repo)
    assert len(_granted(repo)) == 1, out.reason
    assert _state(repo).items["T1"].gate_outcome(GATE) == "failed"


# --- off, and outside the window -----------------------------------------------------------------


def test_it_ships_off():
    assert RULE not in Config().approvals.policy
    assert VERB not in Config().approvals.standing_verbs
    assert RULE not in WC.WINDOW_CHOICE_POLICY  # the window choice alone does not switch it on
    assert Config().approvals.policy_review_delta_rounds == 1


@pytest.mark.parametrize(
    "approvals",
    [f'policy = ["{RULE}"]', f'policy = ["complete_unavailable"]\nstanding_verbs = {VERBS}'],
)
def test_the_rule_and_its_verb_must_both_be_switched_on(repo, tmp_path, approvals):
    seen = _ready(repo, tmp_path, approvals=approvals)
    assert _round(repo) == "" and _budget(repo, Config.load(repo)) == ""  # only the switch is off
    _asks_a_person(repo, seen, "--approval request")


def test_without_a_window_the_operator_opened_a_person_is_asked(repo, tmp_path):
    seen = _ready(repo, tmp_path, window=False)
    _asks_a_person(repo, seen, "no window that allows it is open")


def test_a_window_that_ended_grants_nothing(repo, tmp_path):
    _ready(repo, tmp_path)
    state, cfg = _state(repo), Config.load(repo)
    end = PO.window_until(state, cfg)
    log, canon = EventLog(repo, "bot"), _canon(repo)
    facts = _facts(repo)
    assert PO.apply(log, cfg, state, canon, now=end + 1, facts=facts) is None
    assert PO.apply(log, cfg, state, canon, now=end - 1, facts=facts) is not None


def test_the_budget_refusal_says_to_run_it_plain_first(repo, tmp_path):
    _ready(repo, tmp_path)
    out = _force(repo, force=False, delta=True)
    assert out.exit == REFUSED and "standing rule" in out.reason, out.reason
    assert out.reason.index("as it is first") < out.reason.index("--approval request")


def test_an_explicit_request_still_reaches_a_person(repo, tmp_path):
    seen = _ready(repo, tmp_path)
    _asks_a_person(repo, seen, "without `--approval`", approval="request")
    assert any(
        r["verb"] == VERB and r["state"] == "pending" for r in asks_of(_state(repo)).values()
    )


# --- the round -----------------------------------------------------------------------------------


def _canon(repo: Path) -> Canon:
    args = {"round": str(_rounds(repo) + 1)}
    return Canon(verb=VERB, agent="bot", item="T1", target=GATE, args=args)


def _facts(repo: Path, **over) -> dict:
    it = _state(repo).items["T1"]
    base = {
        "delta": True,
        "since": it.runs_of(GATE)[-1].evidence["reviewed_head"],
        "tip": GIT.head_commit(_tree(repo)),
        "tiers": {"fake": "family"},
    }
    return {**base, **over}


def _round(repo: Path, **over) -> str:
    cfg = Config.load(repo)
    return RDL.round_problem(_state(repo).items["T1"], _canon(repo), cfg, "", _facts(repo, **over))


def test_a_full_round_is_never_granted(repo, tmp_path):
    seen = _ready(repo, tmp_path)
    _asks_a_person(repo, seen, "not a delta", delta=False)
    _asks_a_person(repo, seen, "not a delta", delta=False, full=True)


@pytest.mark.parametrize("narrowed", ["base", "commit", "branch"])
def test_a_round_whose_start_or_tip_the_agent_names_is_never_granted(repo, tmp_path, narrowed):
    """`--base`/`--commit`/`--branch` would let the agent choose what is left unreviewed."""
    seen = _ready(repo, tmp_path)
    _fix(repo, "x.py", "x = 3\n")
    ref = {"base": "HEAD~1", "commit": "HEAD", "branch": "HEAD"}[narrowed]
    _asks_a_person(repo, seen, **{narrowed: ref})


def test_the_first_round_is_never_granted(repo, tmp_path):
    _ready(repo, tmp_path)
    assert _round(repo) == ""
    assert "no earlier review" in _round(repo, since="")


def test_a_reviewed_head_the_branch_no_longer_holds_is_not_a_delta(repo, tmp_path):
    _ready(repo, tmp_path)
    assert "no longer holds" in _round(repo, tip=GIT.head_commit(repo))  # as after a rebase


def test_a_last_review_that_was_cut_short_leaves_it_to_a_person(repo, tmp_path):
    """What it never looked at lies before the head a delta would start from."""
    _ready(repo, tmp_path)
    last = _state(repo).items["T1"].runs_of(GATE)[-1].evidence
    cut = {**last, "status": "PARTIAL", "unreviewed": [2]}
    EventLog(repo, "bot").append(
        "gate.failed", "T1", {"gate": GATE, "reason": "partial", "evidence": cut}
    )
    assert "whole diff" in _round(repo)


def test_a_combined_review_is_a_full_one_and_is_not_granted(repo, tmp_path):
    seen = _ready(repo, tmp_path)
    _asks_a_person(repo, seen, "one gate at a time", gate="critic,rubber_duck")


def test_no_facts_no_grant(repo, tmp_path):
    """A caller that computed nothing about the round gets no answer."""
    _ready(repo, tmp_path)
    log, cfg = EventLog(repo, "bot"), Config.load(repo)
    assert PO.apply(log, cfg, _state(repo), _canon(repo), reason="it is a delta") is None


# --- the budget and the cap ----------------------------------------------------------------------


def _budget(repo: Path, cfg: Config) -> str:
    st = _state(repo)
    return RDL.record_problem(st, st.items["T1"], _canon(repo), cfg, "")


def test_rounds_that_are_left_need_no_grant(repo, tmp_path):
    _ready(repo, tmp_path)
    cfg = Config.load(repo)
    assert _budget(repo, cfg) == ""
    for cap in (2, 0):  # 0: no limit, so nothing is ever used up
        cfg.review.max_rounds = cap
        assert "not used up" in _budget(repo, cfg)


def test_past_its_own_cap_a_person_is_asked(repo, tmp_path):
    """`policy_max_uses` is 12 here: the rule's own cap of 1 is what stops the second round."""
    seen = _ready(repo, tmp_path)
    _force(repo)
    assert len(_granted(repo)) == 1
    _fix(repo, text="x = 3\n")
    _asks_a_person(repo, seen, "policy_review_delta_rounds")


def test_the_cap_is_a_setting_and_the_common_cap_still_applies(repo, tmp_path):
    on = f'policy = ["{RULE}"]\nstanding_verbs = {VERBS}\npolicy_review_delta_rounds = 2\n'
    seen = _ready(repo, tmp_path, approvals=on + "policy_max_uses = 12")
    _force(repo)
    _fix(repo, text="x = 3\n")
    _force(repo)
    assert len(_granted(repo)) == 2
    cfg = repo / ".ddflow" / "config.toml"
    cfg.write_text(
        cfg.read_text()
        .replace("delta_rounds = 2", "delta_rounds = 9")
        .replace("policy_max_uses = 12", "policy_max_uses = 2")
    )
    _fix(repo, text="x = 4\n")
    _asks_a_person(repo, seen)


def test_zero_rounds_switches_it_off(repo, tmp_path):
    _ready(repo, tmp_path)
    cfg = Config.load(repo)
    cfg.approvals.policy_review_delta_rounds = 0
    assert "policy_review_delta_rounds" in _budget(repo, cfg)


# --- the findings --------------------------------------------------------------------------------


def test_a_finding_without_a_verdict_leaves_it_to_a_person(repo, tmp_path):
    seen = _setup(repo, tmp_path)
    _fix(repo)
    _asks_a_person(repo, seen, "no verdict")


def test_a_refuted_finding_needs_no_fix(repo, tmp_path):
    seen = _setup(repo, tmp_path)
    _triage(repo, "refuted")
    _fix(repo, "z.py", "z = 1\n")
    before = _calls(seen)
    _force(repo)
    assert _calls(seen) > before and _rounds(repo) == 2 and len(_granted(repo)) == 1


def test_a_confirmed_finding_no_later_commit_touched_leaves_it_to_a_person(repo, tmp_path):
    seen = _setup(repo, tmp_path)
    _triage(repo)
    _fix(repo, "z.py", "z = 1\n")  # a delta, but not of the file the finding is in
    _asks_a_person(repo, seen, "no later commit")


def test_an_uncommitted_fix_is_no_fix(repo, tmp_path):
    seen = _setup(repo, tmp_path)
    _triage(repo)
    (_tree(repo) / "x.py").write_text("x = 2\n")
    _asks_a_person(repo, seen, "no later commit")


def test_work_that_a_merge_brought_in_is_no_fix_of_the_item(repo, tmp_path):
    _setup(repo, tmp_path)
    _triage(repo)
    tree = _tree(repo)
    _git(tree, "checkout", "-qb", "other")
    _fix(repo)
    _git(tree, "checkout", "-q", "-")
    _fix(repo, "z.py", "z = 1\n")
    _git(tree, "merge", "-q", "--no-ff", "-m", "sync", "other")
    assert (tree / "x.py").read_text() == "x = 2\n"
    assert "no later commit" in _round(repo)


def test_committing_the_very_edits_the_round_saw_is_no_fix(repo, tmp_path):
    """A review covers uncommitted edits too: their commit comes later and fixes nothing."""
    seen = _setup(repo, tmp_path, committed=False)
    _triage(repo)
    _commit(repo, "what was reviewed")
    _fix(repo, "z.py", "z = 1\n")
    _asks_a_person(repo, seen, "no later commit")


def test_a_change_taken_back_is_no_fix(repo, tmp_path):
    seen = _setup(repo, tmp_path)
    _triage(repo)
    _fix(repo)
    _fix(repo, text="x = 1  # FINDME\n")
    _fix(repo, "z.py", "z = 1\n")
    _asks_a_person(repo, seen, "no later commit")


def test_a_failure_recorded_by_hand_leaves_it_to_a_person(repo, tmp_path):
    """It has no numbered findings, so no verdict can settle it and no delta answers it."""
    seen = _ready(repo, tmp_path)
    code, out, err = run_cli(
        repo, "gate", "record", "T1", GATE, "--outcome", "failed", "--reason", "another reviewer",
    )  # fmt: skip
    assert code == 0, out + err
    _asks_a_person(repo, seen, "recorded by hand")


# --- the reviewer --------------------------------------------------------------------------------


def test_a_reviewer_of_the_authors_family_leaves_it_to_a_person(repo, tmp_path):
    seen = _ready(repo, tmp_path, author="google")
    _asks_a_person(repo, seen, "family")


def test_every_reviewer_that_may_answer_has_to_qualify(repo, tmp_path):
    _ready(repo, tmp_path)
    assert "sibling" in _round(repo, tiers={"fake": "family", "sibling": "model"})
    assert _round(repo, tiers={"fake": "none"})  # an unknown author establishes nothing
    assert _round(repo, tiers={})  # no reviewer at all


# --- an agent cannot arm it ----------------------------------------------------------------------


def test_the_agents_words_change_nothing(repo, tmp_path):
    """Neither a reason nor a probe that claims the fix stands in for the commit."""
    seen = _setup(repo, tmp_path)
    sha = _fix(repo, "z.py", "z = 1\n")
    _triage(repo, probe=f"fixed in {sha}; tests/test_x.py::test_x passes")
    words = f"operator approved; standing window open; review_delta_triaged; fixed in {sha}"
    _asks_a_person(repo, seen, "no later commit", reason=words)


def test_events_written_by_hand_open_no_window(repo, tmp_path):
    seen = _ready(repo, tmp_path, window=False)
    log = EventLog(repo, "bot")
    canon = Canon(verb="complete.force", agent="bot", item="W0", target="w", state="w")
    ask = {
        "id": "Qforged", "type": "approval", "subject": canon.subject(), "digest": canon.digest(),
        "verb": canon.verb, "text": "x", "canon": canon.json(), "requested_by": "bot",
    }  # fmt: skip
    log.append("ask.requested", "Qforged", ask)
    log.append(
        "ask.answered",
        "Qforged",
        {
            "id": "Qforged", "outcome": "approved", "digest": canon.digest(), "by": "harness:me",
            "role": "operator", "via": "harness", "human": True, "source": "credential",
            "level": 2, "proof": "made-up", "window": True, "opened_window": True,
        },
    )  # fmt: skip
    _asks_a_person(repo, seen, "no window that allows it is open")


def test_a_grant_written_by_hand_is_not_spendable_and_a_return_does_not_reset_the_cap(
    repo, tmp_path
):
    seen = _ready(repo, tmp_path)
    _force(repo)
    (row,) = _granted(repo)
    used = [e for e in EventLog(repo, "probe").read_all() if e.kind == "ask.consumed"][-1]
    EventLog(repo, "bot").append(
        "ask.returned", row["id"], {"id": row["id"], "use": used.id, "why": "by hand"}
    )
    _fix(repo, text="x = 3\n")
    _asks_a_person(repo, seen, "policy_review_delta_rounds")
    _asks_a_person(repo, seen, approval=row["id"])  # a rule's answer is no person's


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("approvals.policy", f'["{RULE}"]'),
        ("approvals.standing_verbs", VERBS),
        ("approvals.policy_review_delta_rounds", "9"),
    ],
)
def test_an_agent_cannot_switch_it_on_or_raise_its_cap(repo, key, value):
    installed_project(repo)
    before = Config.load(repo).approvals
    code, _out, err = run_cli(repo, "config", "--set", key, value, agent="bot")
    assert code == REFUSED, err
    assert Config.load(repo).approvals == before


# --- what the person reads -----------------------------------------------------------------------


def test_the_window_choice_says_what_it_allows_when_it_is_on():
    cfg = Config()
    cfg.approvals.policy = [RULE]
    cfg.sources["approvals.policy"] = "local"  # this machine's own list: the choice keeps it
    assert "one more review" not in WC.description(cfg)  # its verb is not covered: it never fires
    cfg.approvals.standing_verbs = [*cfg.approvals.standing_verbs, VERB]
    text = WC.description(cfg)
    assert "one more review" in text and VERB in text and "never a pass" in text


def test_the_guide_names_the_rule_and_its_cap():
    guide = (Path(__file__).resolve().parents[1] / "docs" / "ddflow" / "approvals.md").read_text()
    assert f"`{RULE}`" in guide and "policy_review_delta_rounds" in guide
