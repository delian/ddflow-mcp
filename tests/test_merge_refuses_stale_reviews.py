"""B978b46ac45: plain `ddflow merge` landed an item whose reviewer gates had passed on an older
tree and that had an operator approval pending, exit 0, naming neither. `[merge].fresh_gates`
now holds the reviewer gates too (judged by the review's own rule, the one `complete` prints as
"passed on a different tree"), and `[merge].pending_asks` refuses while a person's answer is
owed (operator Q6a5b8133bb). Each refusal names the gate or the request and the next call."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from conftest import pass_pipeline, run_cli
from test_merge_queue import _finish, _landed, proj  # noqa: F401
from test_release_at_enqueue import rp  # noqa: F401
from test_stop_lands_nothing import _ask, _stale_review
from test_stop_protocol import AGENT, _as, _git, _item, _kinds
from test_stop_protocol_stop import _ready_to_land, _tool

from ddflow.core.handlers.asks import asks_of
from ddflow.core.model import fold
from ddflow.infra.log import EventLog


def _merge(repo, *argv, item="T1"):
    code, out, err = _as(repo, AGENT, "merge", item, *argv)
    return code, " ".join((out + err).split())


def _held(repo, tree) -> None:
    """Refused before any git action: nothing landed, the lease and the tree stand."""
    it = _item(repo)
    assert it.state == "running" and not it.merged_sha and it.lease.holder == AGENT
    assert tree.is_dir() and not (repo / "a.py").exists()


def _config(repo, *pairs: str) -> None:
    for key, value in zip(pairs[::2], pairs[1::2], strict=True):
        code, out, err = run_cli(repo, "config", key, value)
        assert code == 0, out + err


def test_a_fresh_item_with_nothing_pending_lands(repo):
    _ready_to_land(repo)
    code, text = _merge(repo)
    assert code == 0, text
    assert _item(repo).merged_sha and (repo / "a.py").exists()


def test_a_review_passed_on_an_older_tree_refuses_the_merge_and_names_the_next_call(repo):
    tree = _stale_review(repo)
    code, text = _merge(repo)
    assert code == 3, text
    assert "rubber_duck evidence is stale" in text and "a.py" in text
    assert "ddflow review T1 --gate rubber_duck" in text
    assert "[merge].fresh_gates" in text and "stale_gate_evidence" in text
    _held(repo, tree)


def test_the_refusal_is_the_same_over_mcp(repo):
    tree = _stale_review(repo)
    body = _tool(repo, "ddflow_merge", id="T1")
    assert "rubber_duck" in json.dumps(body) and "stale" in json.dumps(body), body
    _held(repo, tree)


def test_a_fresh_review_gate_after_the_stale_one_is_named_next(repo):
    """One refusal per call, the first stale gate: once it is fresh the next one is named."""
    tree = _stale_review(repo)
    args = ["--outcome", "passed", "--evidence", "again", "--model", "gemini-3-pro"]
    assert run_cli(repo, "gate", "record", "T1", "rubber_duck", *args)[0] == 0
    code, text = _merge(repo)
    assert (
        code == 3 and "critic evidence is stale" in text and "rubber_duck evidence" not in text
    ), text
    assert run_cli(repo, "gate", "record", "T1", "critic", *args)[0] == 0
    code, text = _merge(repo)
    assert code == 0, text
    assert tree is not None and _item(repo).merged_sha


def test_a_pending_approval_bound_to_the_item_refuses_the_merge_and_names_it(repo):
    tree = _ready_to_land(repo)
    ask = _ask(
        repo, "request", "gate.skip.failed_review", "--item", "T1", "--target", "critic",
        "--reason", "one more round",
    )  # fmt: skip
    code, text = _merge(repo)
    assert code == 3, text
    assert ask in text and f"ddflow wait --approval {ask}" in text
    assert f"ddflow approvals withdraw {ask}" in text and "pending_asks" in text
    _held(repo, tree)


def test_a_pending_request_and_a_stale_review_are_both_named_in_one_refusal(repo):
    """The incident's state: two reviews passed on an older tree and an approval pending."""
    tree = _stale_review(repo)
    ask = _ask(
        repo, "request", "gate.skip.failed_review", "--item", "T1", "--target", "critic",
        "--reason", "one more round",
    )  # fmt: skip
    code, text = _merge(repo)
    assert code == 3 and ask in text, text
    assert "rubber_duck evidence is stale" in text and "critic evidence is stale" in text, text
    _held(repo, tree)


def test_an_open_question_bound_to_the_item_refuses_the_merge_too(repo):
    tree = _ready_to_land(repo)
    ask = _ask(repo, "question", "land it or hold it?", "--item", "T1", "--key", "k1")
    code, text = _merge(repo)
    assert code == 3 and ask in text, text
    _held(repo, tree)


def test_the_holders_own_pending_pin_request_holds_the_merge_though_it_names_no_item(repo):
    """A `pins.regenerate` request names the pin, not the item: the merge still sees it."""
    tree = _ready_to_land(repo)
    _as(repo, AGENT, "pins", "regenerate", "--approval", "request")
    rows = asks_of(fold(EventLog(repo).read_all(), strict=False)).values()
    asks = [r["id"] for r in rows if r["verb"] == "pins.regenerate"]
    assert len(asks) == 1, rows
    code, text = _merge(repo)
    assert code == 3 and asks[0] in text and "pin re-record" in text, text
    _held(repo, tree)


def test_another_agents_pin_request_does_not_hold_this_merge(repo):
    _ready_to_land(repo)
    _as(repo, "someone-else", "pins", "regenerate", "--approval", "request")
    rows = asks_of(fold(EventLog(repo).read_all(), strict=False)).values()
    theirs = [r for r in rows if r["verb"] == "pins.regenerate"]
    assert len(theirs) == 1 and theirs[0]["requested_by"] == "someone-else", rows
    code, text = _merge(repo)
    assert code == 0, text


def test_a_withdrawn_request_no_longer_holds_the_merge(repo):
    """How an agent gets unstuck without the operator's shell: it withdraws its own request."""
    _ready_to_land(repo)
    ask = _ask(repo, "question", "land it or hold it?", "--item", "T1", "--key", "k1")
    assert _merge(repo)[0] == 3
    code, out, err = _as(repo, AGENT, "approvals", "withdraw", ask)
    assert code == 0, out + err
    code, text = _merge(repo)
    assert code == 0, text


def test_a_request_about_another_item_does_not_hold_this_one(repo):
    _ready_to_land(repo)
    assert run_cli(repo, "task", "add", "T2", "--title", "other", "--globs", "z.py")[0] == 0
    _ask(repo, "question", "about the other one", "--item", "T2", "--key", "k2")
    code, text = _merge(repo)
    assert code == 0, text


@pytest.mark.parametrize(
    ("knob", "value"),
    [("merge.stale_gate_evidence", "off"), ("merge.fresh_gates", '["ci", "unit_tests"]')],
)
def test_the_knobs_turn_the_review_check_off(repo, knob, value):
    _stale_review(repo)
    _config(repo, knob, value)
    code, text = _merge(repo)
    assert code == 0, text


SECURITY = (
    '[gate.security]\ntitle = "Security review"\nreviewer = "different_family"\nprompt = "Review it."\n'
    'evidence = true\n[gates]\ntask_pipeline = ["implement", "rubber_duck", "security", "merge"]\n'
)


def _stale_security_review(repo, fresh: str = ""):
    """A project's own reviewer gate, passed before the item's code moved; the others after."""
    from conftest import append_config

    assert run_cli(repo, "init")[0] == 0
    err, _path = append_config(
        repo, SECURITY + (f"[merge]\nfresh_gates = {fresh}\n" if fresh else "")
    )
    assert not err, err
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "adopt, with a security review gate")
    tree = _ready_to_land(repo)
    code, out, err = run_cli(repo, "--json", "gate", "status", "T1")
    assert code == 0 and "security" in json.loads(out)["pipeline"], out + err
    assert _item(repo).gates["security"].outcome == "passed"
    (tree / "a.py").write_text("x = 1\n\n\ndef new_behaviour():\n    return 2\n")
    _git(tree, "commit", "-qam", "a change after the security review")
    for gate in ("implement", "rubber_duck"):
        args = ["--outcome", "passed", "--evidence", f"{gate} again", "--model", "gemini-2.5-pro"]
        assert (
            run_cli(repo, "gate", "record", "T1", gate, *args[: 4 if gate == "implement" else 6])[0]
            == 0
        )
    return tree


def test_a_projects_own_reviewer_gate_is_checked_by_default(repo):
    """B46c07428d2: `@reviewers` in the shipped list is every reviewer gate the project defines,
    not three names."""
    tree = _stale_security_review(repo)
    code, text = _merge(repo)
    assert code == 3 and "security evidence is stale" in text, text
    assert "ddflow review T1 --gate security" in text
    _held(repo, tree)


def test_a_list_without_the_word_checks_only_the_gates_it_names(repo):
    _stale_security_review(repo, fresh='["ci", "unit_tests", "rubber_duck"]')
    code, text = _merge(repo)
    assert code == 0, text


def test_a_released_queue_entry_waits_for_its_filers_pin_request(rp):  # noqa: F811
    """Bfc85d019fe: a release ends the lease, so the entry remembers who released it; that
    agent's pending pin re-record request parks the landing and is named."""
    _finish(rp, "T1")
    code, out, err = run_cli(rp, "--json", "queue", "add", "T1", "--release", agent="t1")
    assert code == 0 and json.loads(out)["released"] is True, out + err
    run_cli(rp, "pins", "regenerate", "--approval", "request", agent="someone-else")
    asks = lambda: list(asks_of(fold(EventLog(rp).read_all(), strict=False)).values())  # noqa: E731
    theirs = [r["id"] for r in asks() if r["requested_by"] == "someone-else"]
    assert len(theirs) == 1, asks()
    run_cli(rp, "pins", "regenerate", "--approval", "request", agent="t1")
    mine = [r["id"] for r in asks() if r["requested_by"] == "t1"]
    assert len(mine) == 1 and len(asks()) == 2, asks()
    code, out, err = run_cli(rp, "--json", "queue", "run", agent="integrator")
    row = json.loads(out)["processed"][0]
    assert code == 1 and row["state"] == "parked" and mine[0] in row["reason"], out + err
    assert "pin re-record" in row["reason"] and _landed(rp) == []
    assert theirs[0] not in row["reason"], row["reason"]


def test_a_new_holder_does_not_hide_the_releasing_agents_pin_request(rp):  # noqa: F811
    """Another agent takes the item while its released entry waits: the filer's request still
    holds the landing, by that agent's own `merge` too."""
    _finish(rp, "T1")
    assert run_cli(rp, "queue", "add", "T1", "--release", agent="t1")[0] == 0
    run_cli(rp, "pins", "regenerate", "--approval", "request", agent="t1")
    rows = asks_of(fold(EventLog(rp).read_all(), strict=False)).values()
    mine = [r["id"] for r in rows if r["requested_by"] == "t1"]
    assert len(mine) == 1, rows
    assert run_cli(rp, "claim", "T1", agent="b")[0] == 0
    code, out, err = run_cli(rp, "merge", "T1", agent="b")
    assert code == 3 and mine[0] in out + err, out + err
    assert f"{mine[0]}: t1's pin re-record" in out + err, out + err  # whose it is, not the holder's
    assert _landed(rp) == []


def test_another_agents_pin_request_does_not_park_a_released_entry(rp):  # noqa: F811
    _finish(rp, "T1")
    assert run_cli(rp, "queue", "add", "T1", "--release", agent="t1")[0] == 0
    run_cli(rp, "pins", "regenerate", "--approval", "request", agent="someone-else")
    rows = asks_of(fold(EventLog(rp).read_all(), strict=False)).values()
    assert [r["requested_by"] for r in rows] == ["someone-else"], rows
    code, out, err = run_cli(rp, "queue", "run", agent="integrator")
    assert code == 0 and _landed(rp) == ["T1"], out + err


def test_pending_asks_off_lands_over_a_pending_request(repo):
    _ready_to_land(repo)
    _ask(repo, "question", "land it or hold it?", "--item", "T1", "--key", "k1")
    _config(repo, "merge.pending_asks", "off")
    code, text = _merge(repo)
    assert code == 0, text


def test_refuse_is_the_shipped_default_of_both():
    from ddflow.config import Config

    cfg = Config()
    assert cfg.merge.pending_asks == "refuse" and cfg.merge.stale_gate_evidence == "refuse"
    assert cfg.merge.fresh_gates == ["ci", "unit_tests", "@reviewers"]


@pytest.mark.parametrize("outcome", ["skipped", "unavailable"])
def test_a_review_recorded_skipped_or_unavailable_is_an_outcome_not_a_stale_pass(repo, outcome):
    """A gate set aside with a reason claims nothing about a tree; `[merge].require_gates`
    is what weighs it."""
    tree = _stale_review(repo)
    for gate in ("rubber_duck", "critic"):
        args = ["--outcome", outcome, "--reason", "the reviewer endpoint is down"]
        assert run_cli(repo, "gate", "record", "T1", gate, *args)[0] == 0
    code, text = _merge(repo)
    assert "evidence is stale" not in text, text
    assert code == 0 and tree is not None, text


def test_a_wording_only_edit_after_the_review_does_not_stale_it(repo):
    """`[review].doc_globs`: a reviewed document that moved is not new work, as at complete."""
    tree = _ready_to_land(repo, name="README.md")
    (tree / "README.md").write_text("x = 1\n\nclearer wording\n")
    _git(tree, "commit", "-qam", "wording")
    code, text = _merge(repo)
    assert code == 0, text


def test_a_sync_that_only_brings_mains_change_to_a_shared_file_does_not_stale_the_review(repo):
    """B4b94cc1dc6: main changed a `[lease].shared_globs` file the item also changes; the merge
    of main moves its content, the item's own commits since the review do not touch it."""
    (repo / "pins.txt").write_text("one\n\n\n\n\n\nlast\n")
    _git(repo, "add", "pins.txt")
    _git(repo, "commit", "-qm", "a shared pin file")
    _config(repo, "lease.shared_globs", '["pins.txt"]')
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "config")
    tree = _ready_to_land(repo, name="a.py")
    (tree / "pins.txt").write_text("one\n\n\n\n\n\nlast\nmine\n")
    _git(tree, "commit", "-qam", "the item's own line in the pin file")
    pass_pipeline(repo, "T1", omit=("merge",))  # every gate again, on the item's own pin line
    (repo / "pins.txt").write_text("zero\none\n\n\n\n\n\nlast\n")
    _git(repo, "commit", "-qam", "main changes the pin file")
    _git(tree, "merge", "-q", "--no-edit", _git(repo, "rev-parse", "HEAD").strip())
    code, text = _merge(repo)
    assert "evidence is stale" not in text, text
    assert code == 0, text


def test_the_items_own_later_edit_of_a_shared_file_still_stales_the_review(repo):
    """The name is one git quotes in its plain output: it is read as the path it is."""
    (repo / "pins é.txt").write_text("one\n")
    _git(repo, "add", "pins é.txt")
    _git(repo, "commit", "-qm", "a shared pin file")
    _config(repo, "lease.shared_globs", '["pins é.txt"]')
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "config")
    tree = _ready_to_land(repo, name="a.py")
    (tree / "pins é.txt").write_text("one\nmine\n")
    _git(tree, "commit", "-qam", "the item's own line in the pin file")
    pass_pipeline(repo, "T1", omit=("merge",))
    (tree / "pins é.txt").write_text("one\nmine\nand more of mine\n")
    _git(tree, "commit", "-qam", "the item edits the pin file after the review")
    code, text = _merge(repo)
    assert code == 3 and "pins é.txt" in text, text
    _held(repo, tree)


def test_an_edit_of_a_shared_file_that_arrives_by_a_side_branch_of_the_item_still_stales(repo):
    """Only what the base brought is exempt: the item's own commit on a branch it merges in
    is not on the first-parent line, and is the item's work all the same."""
    (repo / "pins.txt").write_text("one\n")
    _git(repo, "add", "pins.txt")
    _git(repo, "commit", "-qm", "a shared pin file")
    _config(repo, "lease.shared_globs", '["pins.txt"]')
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "config")
    tree = _ready_to_land(repo, name="a.py")
    (tree / "pins.txt").write_text("one\nmine\n")
    _git(tree, "commit", "-qam", "the item's own line in the pin file")
    pass_pipeline(repo, "T1", omit=("merge",))
    _git(tree, "checkout", "-q", "-b", "side")
    (tree / "pins.txt").write_text("one\nmine\nfrom the side branch\n")
    _git(tree, "commit", "-qam", "the item edits the pin file on a side branch")
    _git(tree, "checkout", "-q", "ddflow/T1")
    _git(tree, "merge", "-q", "--no-ff", "--no-edit", "side")
    code, text = _merge(repo)
    assert code == 3 and "pins.txt" in text and "evidence is stale" in text, text
    _held(repo, tree)


@pytest.mark.parametrize(
    ("resolved", "code"), [("one mine and theirs, resolved by hand\n", 3), ("one theirs\n", 0)]
)
def test_a_conflict_in_a_shared_file_resolved_by_the_item_still_stales_the_review(
    repo, resolved, code
):
    """The resolution is written by the merge commit itself: nobody reviewed it. Taking main's
    side whole is not one: the item then changes nothing in the file, which is no stale
    evidence at `complete` either (one rule), and the command gates are judged by commit."""
    (repo / "pins é.txt").write_text("one\n")
    _git(repo, "add", "pins é.txt")
    _git(repo, "commit", "-qm", "a shared pin file")
    _config(repo, "lease.shared_globs", '["pins é.txt"]')
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "config")
    tree = _ready_to_land(repo, name="a.py")
    (tree / "pins é.txt").write_text("one mine\n")
    _git(tree, "commit", "-qam", "the item's own edit of the pin line")
    pass_pipeline(repo, "T1", omit=("merge",))
    (repo / "pins é.txt").write_text("one theirs\n")
    _git(repo, "commit", "-qam", "main edits the same line")
    main = _git(repo, "rev-parse", "HEAD").strip()
    with pytest.raises(Exception, match="merge"):  # the conflict: git exits 1
        _git(tree, "merge", "-q", "--no-edit", main)
    (tree / "pins é.txt").write_text(resolved)
    _git(tree, "add", "pins é.txt")
    _git(tree, "commit", "-qm", "merge main, conflict resolved")
    got, text = _merge(repo)
    assert got == code, text
    assert ("pins é.txt" in text and "evidence is stale" in text) == bool(code), text
    if code:
        _held(repo, tree)


def test_a_branch_moved_back_behind_the_round_gets_no_shared_file_exemption(repo):
    """The round's head is no longer in the branch: nothing since it is a sync, so the shared
    file the review saw and the branch no longer holds as reviewed is a difference."""
    (repo / "pins.txt").write_text("one\n")
    _git(repo, "add", "pins.txt")
    _git(repo, "commit", "-qm", "a shared pin file")
    _config(repo, "lease.shared_globs", '["pins.txt"]')
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "config")
    tree = _ready_to_land(repo, name="a.py")
    (tree / "pins.txt").write_text("one\nmine\n")
    _git(tree, "commit", "-qam", "the item's own line in the pin file")
    (tree / "pins.txt").write_text("one\nmine\nreviewed fix\n")
    _git(tree, "commit", "-qam", "the line the review saw")
    pass_pipeline(repo, "T1", omit=("merge",))
    _git(tree, "reset", "-q", "--hard", "HEAD~1")  # the branch drops the reviewed commit
    code, text = _merge(repo)
    assert code == 3 and "pins.txt" in text and "evidence is stale" in text, text
    _held(repo, tree)


def test_a_rechecked_landing_excuses_the_command_gates_but_not_a_partial_review(repo):
    """The merge queue re-runs ci and unit_tests before it lands (`rechecked`), never a review."""
    from test_merge_stale_gate_head import _commit, _head, _setup

    from ddflow.api._base import _load_fresh
    from ddflow.services.gates.stale_head import stale_gate_blockers

    _setup(repo)
    files = {"reviewed_paths": {"x.py": "100644 0"}}
    # standards: a review recorded with no file list (by hand, or by an older ddflow)
    none = {"reviewed_paths": {}}  # rubber_duck: an empty list is no list either
    for gate, extra in (
        ("ci", {}), ("unit_tests", {}), ("critic", files), ("standards", {}), ("rubber_duck", none)
    ):  # fmt: skip
        evidence = {"ran_in": {"head": _head(repo)}, **extra}
        data = {"gate": gate, "by": "ddflow", "reason": "partial", "evidence": evidence}
        # the empty list is on a PASSED review: the outcome the review rule takes
        kind = "gate.passed" if gate == "rubber_duck" else "gate.partial"
        EventLog(repo, "ddflow-gate-run").append(kind, "T1", data)
    _commit(repo, "x.py", "x = 2\n")
    _log, cfg, st = _load_fresh(repo, "")
    cfg.merge.fresh_gates = ["ci", "unit_tests", "critic", "standards", "rubber_duck"]

    def stale(**kw):
        found = stale_gate_blockers(
            repo, cfg, st, "T1", "feat", "main", reviews=lambda _h: {}, **kw
        )
        return [b.split()[0] for b in found]

    assert stale(rechecked=True) == ["critic", "standards", "rubber_duck"]
    # a queue told to leave unit_tests out re-ran ci alone: only ci is excused
    assert stale(rechecked=("ci",)) == ["unit_tests", "critic", "standards", "rubber_duck"]
    assert stale() == ["ci", "unit_tests", "critic", "standards", "rubber_duck"]
    # the word is spelled out by the function itself, for every caller
    cfg.merge.fresh_gates = ["ci", "@reviewers"]
    assert sorted(stale()) == ["ci", "critic", "rubber_duck", "standards"]


def test_a_review_that_cannot_be_compared_is_judged_by_its_commit_not_as_fresh(repo, monkeypatch):
    """Legacy evidence or an unreadable tree: "could not tell" is not a pass. The review rule
    says so with an empty reason and the commit the review ran at decides."""
    from test_merge_stale_gate_head import _commit, _head, _setup

    from ddflow.api._base import _load_fresh
    from ddflow.services.completion import review_fresh as RF
    from ddflow.services.gates.stale_head import stale_gate_blockers
    from ddflow.services.gates.stale_why import StaleNote

    _setup(repo)
    evidence = {"ran_in": {"head": _head(repo)}, "reviewed_paths": {"x.py": "100644 0"}}
    data = {"gate": "critic", "by": "ddflow", "evidence": evidence}
    EventLog(repo, "ddflow-gate-run").append("gate.passed", "T1", data)
    _commit(repo, "x.py", "x = 2\n")
    _log, cfg, st = _load_fresh(repo, "")
    cfg.merge.fresh_gates = ["critic"]
    note = StaleNote("critic", "the tree could not be read", unverified=True)
    monkeypatch.setattr(RF.G, "stale_evidence_detail", lambda *_a, **_k: [note])
    monkeypatch.setattr(RF, "refine_stale_notes", lambda notes, *_a, **_k: notes)
    monkeypatch.setattr(RF, "changed_paths", lambda *_a, **_k: ["x.py"])
    told = RF.stale_reviews(repo, cfg, st, st.items["T1"], repo, _head(repo), ["critic"], "main")
    assert told == {"critic": ""}
    found = stale_gate_blockers(repo, cfg, st, "T1", "feat", "main", reviews=lambda _h: told)
    assert len(found) == 1 and "critic evidence is stale: it was recorded passed at" in found[0]
    fresh = stale_gate_blockers(repo, cfg, st, "T1", "feat", "main", reviews=lambda _h: {})
    assert fresh == []  # the review rule found it fresh: its commit is not asked
    # the same "could not tell" for a review recorded at the head that lands: nothing moved
    # since its commit, so it is not refused either
    data = {
        "gate": "critic",
        "by": "ddflow",
        "evidence": {**evidence, "ran_in": {"head": _head(repo)}},
    }
    EventLog(repo, "ddflow-gate-run").append("gate.passed", "T1", data)
    _log, cfg, st = _load_fresh(repo, "")
    cfg.merge.fresh_gates = ["critic"]
    assert (
        RF.stale_reviews(repo, cfg, st, st.items["T1"], repo, _head(repo), ["critic"], "main")
        == told
    )
    assert stale_gate_blockers(repo, cfg, st, "T1", "feat", "main", reviews=lambda _h: told) == []


def test_the_word_reviewers_means_the_projects_own_gates_for_every_caller(repo):
    """One reading of `@reviewers`, the function's own: no caller can get the built-in three."""
    from conftest import append_config

    from ddflow.api._base import _load_fresh
    from ddflow.services import gates as G

    assert run_cli(repo, "init")[0] == 0
    err, _path = append_config(repo, SECURITY)
    assert not err, err
    _log, cfg, _st = _load_fresh(repo, "")
    named = G.fresh_gates(repo, cfg)
    assert named[:2] == ["ci", "unit_tests"] and "security" in named and "@reviewers" not in named
    assert {"rubber_duck", "critic", "standards"} <= set(named) and len(named) == len(set(named))


@pytest.mark.parametrize("empty", [{}, {"tree_sha": "", "review_kind": ""}])
def test_a_legacy_review_record_with_only_its_file_list_is_compared_by_it(repo, empty):
    """B0a3ea4b1a4: a passed review that carries `reviewed_paths` and nothing else (no
    review_kind, no tree) is still compared file by file; it is not taken as fresh."""
    tree = _ready_to_land(repo)
    paths = _item(repo).gates["critic"].evidence["reviewed_paths"]
    assert paths, "the fixture's review recorded no files"
    data = {"gate": "critic", "by": "old-ddflow", "evidence": {"reviewed_paths": paths, **empty}}
    EventLog(repo, "old-ddflow").append("gate.passed", "T1", data)
    kept = _item(repo).gates["critic"].evidence
    assert kept["reviewed_paths"] == paths
    assert not any(kept.get(k) for k in ("tree_sha", "source_tree", "review_kind")), kept
    (tree / "a.py").write_text("x = 1\n\n\ndef new_behaviour():\n    return 2\n")
    _git(tree, "commit", "-qam", "a change after the legacy review")
    pass_pipeline(repo, "T1", omit=("merge", "critic"))
    code, text = _merge(repo)
    assert code == 3 and "critic evidence is stale" in text and "a.py" in text, text
    _held(repo, tree)


def test_the_commit_fallback_reads_the_head_the_review_was_about(repo):
    """B0a3ea4b1a4: a partial review, or one with no file list, names the commit it reviewed
    as `reviewed_head` / `reviewed_sha`; a newer measurement beside it does not make it fresh."""
    from test_merge_stale_gate_head import _commit, _head, _setup

    from ddflow.api._base import _load_fresh
    from ddflow.services.gates.stale_head import stale_gate_blockers

    _setup(repo)
    old = _head(repo)
    _commit(repo, "x.py", "x = 2\n")
    new = {"ran_in": {"head": _head(repo)}}  # measured when recorded, after the review
    for gate, kind, extra in (
        ("critic", "gate.partial", {"reviewed_head": old}),
        ("standards", "gate.passed", {"reviewed_sha": old, **new}),
        ("rubber_duck", "gate.partial", {"reviewed_head": _head(repo)}),
    ):
        data = {"gate": gate, "by": "ddflow", "reason": "partial", "evidence": extra}
        EventLog(repo, "ddflow-gate-run").append(kind, "T1", data)
    _log, cfg, st = _load_fresh(repo, "")
    cfg.merge.fresh_gates = ["critic", "standards", "rubber_duck"]
    found = stale_gate_blockers(repo, cfg, st, "T1", "feat", "main", reviews=lambda _h: {})
    assert [b.split()[0] for b in found] == ["critic", "standards"], found
    assert old[:12] in found[0] and old[:12] in found[1]


def test_a_reviewed_commit_git_cannot_read_leaves_the_measured_head_to_decide(repo):
    """A `reviewed_sha` this clone does not hold (minted elsewhere, or collected) says
    nothing: the head measured with the record decides, as it did before the name was read."""
    from test_merge_stale_gate_head import _commit, _head, _setup

    from ddflow.api._base import _load_fresh
    from ddflow.services.gates.stale_head import stale_gate_blockers

    _setup(repo)
    old = _head(repo)
    _commit(repo, "x.py", "x = 2\n")
    extra = {"reviewed_sha": "0" * 39 + "1", "ran_in": {"head": old}}
    data = {"gate": "critic", "by": "ddflow", "reason": "partial", "evidence": extra}
    EventLog(repo, "ddflow-gate-run").append("gate.partial", "T1", data)
    _log, cfg, st = _load_fresh(repo, "")
    cfg.merge.fresh_gates = ["critic"]
    found = stale_gate_blockers(repo, cfg, st, "T1", "feat", "main", reviews=lambda _h: {})
    assert len(found) == 1 and found[0].startswith("critic") and old[:12] in found[0], found


def test_the_queue_names_only_the_gates_it_ran_itself(monkeypatch):
    """A gate the queue left out (not in the item's pipeline now, unit_tests not asked for)
    was not re-run: its old outcome is still judged by the landing."""
    from ddflow.api import mergequeue_run as MR

    pipe: list[str] = []
    monkeypatch.setattr(MR, "effective_pipeline", lambda *_a: pipe)
    seen = {}
    for name, gates in (
        ("both", ["ci", "unit_tests"]),
        ("docs", ["rules"]),
        ("ut", ["unit_tests"]),
    ):
        pipe[:] = gates
        seen[name] = (MR._ran(None, None, None, True), MR._ran(None, None, None, False))
    assert seen["both"] == (("ci", "unit_tests"), ("ci",))
    assert seen["docs"] == ((), ()) and seen["ut"] == (("unit_tests",), ())


def test_a_partial_review_at_an_older_head_keeps_the_commit_rule(repo):
    """A partial record is not a passed review: it is judged by the commit it ran at, as
    before, and is refused when the item's files changed since."""
    tree = _ready_to_land(repo)
    args = ["--outcome", "partial", "--reason", "one reviewer of two answered"]
    assert run_cli(repo, "gate", "record", "T1", "critic", *args)[0] == 0
    (tree / "a.py").write_text("x = 1\n\n\ndef later():\n    return 3\n")
    _git(tree, "commit", "-qam", "a change after the partial review")
    pass_pipeline(repo, "T1", omit=("merge", "critic"))
    code, text = _merge(repo)
    assert code == 3 and "critic evidence is stale" in text, text
    _held(repo, tree)


def test_a_partial_ci_on_the_tree_that_lands_stays_landable(repo):
    """A ci that ran in selected scope is `partial` with a reason: about this tree, so nothing
    is stale; the reviews are judged by their own rule beside it."""
    _ready_to_land(repo)
    args = ["--outcome", "partial", "--reason", "selected scope; the full run is deferred"]
    assert run_cli(repo, "gate", "record", "T1", "ci", *args)[0] == 0
    code, text = _merge(repo)
    assert code == 0 and "is stale" not in text, text


def test_a_doc_item_is_held_to_the_same_rule(repo):
    """Kind `doc` has its own pipeline; a review in it that passed before the item's code
    moved is as stale, and a wording-only item lands."""
    assert run_cli(repo, "init")[0] == 0
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "adopt")
    assert (
        run_cli(repo, "task", "add", "T1", "--title", "T1", "--kind", "doc", "--globs", "a.py")[0]
        == 0
    )
    code, out, err = _as(repo, AGENT, "--json", "claim", "T1")
    assert code == 0, out + err
    tree = Path(json.loads(out)["worktree"])
    (tree / "a.py").write_text("x = 1\n")
    _git(tree, "add", "a.py")
    _git(tree, "commit", "-qm", "work")
    pass_pipeline(repo, "T1", omit=("merge",))
    pipeline = json.loads(run_cli(repo, "--json", "gate", "status", "T1")[1])["pipeline"]
    reviews = [g for g in pipeline if g in ("rubber_duck", "critic", "standards")]
    (tree / "a.py").write_text("x = 1\n\n\ndef later():\n    return 3\n")
    _git(tree, "commit", "-qam", "a change after the review")
    code, text = _merge(repo)
    assert reviews, pipeline
    assert code == 3 and f"{reviews[0]} evidence is stale" in text, text  # a review, by name
    _held(repo, tree)


def test_the_pull_request_flow_refuses_before_a_request_opens(repo):
    tree = _stale_review(repo)
    _config(repo, "flow.integration", "pr")
    code, text = _merge(repo, "--model", "claude-opus-5")
    assert code == 3 and "rubber_duck evidence is stale" in text, text
    _not_landed_or_parked(repo, tree)


def _not_landed_or_parked(repo, tree) -> None:
    it = _item(repo)
    assert not it.merged_sha and it.state == "running" and tree.is_dir()
    assert not [k for k in _kinds(repo) if k.startswith("pr.")], _kinds(repo)
