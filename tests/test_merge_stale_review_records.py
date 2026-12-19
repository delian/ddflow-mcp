"""B978b46ac45, B0a3ea4b1a4: how `ddflow merge` reads each kind of gate record when it judges
freshness -- a partial or legacy review, the commit a review names, the gates a queue landing
re-ran. The refusals a person meets are in test_merge_refuses_stale_reviews.py."""

from __future__ import annotations

import pytest
from conftest import pass_pipeline, run_cli
from test_merge_refuses_stale_reviews import SECURITY, _held, _merge
from test_stop_protocol import _git, _item
from test_stop_protocol_stop import _ready_to_land

from ddflow.infra.log import EventLog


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
