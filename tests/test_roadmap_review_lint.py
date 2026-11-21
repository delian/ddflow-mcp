"""The findings engine of the roadmap review (RR-lint, D-roadmap-review-modes).

A fixture queue holding one of each class. The load-bearing facts: the mechanical allow-list is
EXACTLY the operator's four classes, a finding's class follows from its kind (an overlap is a
proposal and never mechanical), a claimed or branched item is never a mechanical target, and the
engine is pure (it reads a snapshot and does no I/O).
"""

from __future__ import annotations

from typing import Any

from ddflow.config import Config
from ddflow.core.model import State
from ddflow.services.roadmap_review import classes as C
from ddflow.services.roadmap_review import lint as L
from ddflow.services.roadmap_review import snapshot as S


def item(iid: str, **kw: Any) -> dict[str, Any]:
    d: dict[str, Any] = {
        "id": iid,
        "kind": "task",
        "state": "open",
        "title": f"title of {iid}",
        "body": f"body of {iid}",
        "needs": [],
        "globs": [f"src/{iid}.py"],
        "tags": [],
        "priority": 100,
        "terminal": False,
        "parent": "P",
        "created_at": "2026-11-01T00:00:00Z",
        "claimed": False,
    }
    d.update(kw)
    if d["state"] in ("done", "abandoned"):
        d["terminal"] = True
    return d


def queue(*items: dict[str, Any]) -> dict[str, dict[str, Any]]:
    snap = {i["id"]: i for i in items}
    snap.setdefault("P", item("P", kind="phase", title="phase", body="", globs=[], parent=""))
    return snap


def run(snap, **kw):
    return L.lint(snap, scope=S.scope(snap), **kw)


def kinds(report, cls=None):
    return sorted({f.kind for f in report.findings if cls is None or f.cls == cls})


# -- the allow-list -------------------------------------------------------------------------


def test_the_allow_list_is_exactly_the_four_operator_classes():
    assert set(C.MECHANICAL) == {"stale_needs", "wave_restamp", "moved_globs", "exact_duplicate"}


def test_configuration_can_narrow_the_allow_list_never_extend_it():
    assert C.effective(None) == C.MECHANICAL
    assert C.effective(["stale_needs"]) == ("stale_needs",)
    assert C.effective(["stale_needs", "overlap", "anything"]) == ("stale_needs",)
    assert C.effective([]) == ()
    assert C.classify("overlap", C.MECHANICAL) == C.CLS_PROPOSAL
    assert C.classify("stale_needs", ()) == C.CLS_PROPOSAL


def test_a_detector_cannot_promote_its_own_kind():
    # even handed an allow-list that names a proposal kind, it stays a proposal
    assert C.classify("overlap", ("overlap",)) == C.CLS_PROPOSAL


# -- stale needs ----------------------------------------------------------------------------


def test_a_need_on_a_done_abandoned_or_missing_item_is_mechanical():
    snap = queue(
        item("A", needs=["D", "X", "GONE"]),
        item("D", state="done"),
        item("X", state="abandoned"),
    )
    rep = run(snap)
    stale = [f for f in rep.findings if f.kind == "stale_needs"]
    assert {f.ids for f in stale} == {("A", "D"), ("A", "X"), ("A", "GONE")}
    assert all(f.cls == C.CLS_MECHANICAL for f in stale)
    by_dep = {f.ids[1]: f for f in stale}
    assert by_dep["D"].op == {"op": "needs_remove", "id": "A", "dep": "D"}
    assert "done" in by_dep["D"].evidence
    assert "abandoned" in by_dep["X"].evidence
    assert "missing" in by_dep["GONE"].evidence


def test_a_live_need_is_not_stale():
    rep = run(queue(item("A", needs=["B"]), item("B")))
    assert "stale_needs" not in kinds(rep)


def test_a_claimed_item_is_never_a_mechanical_target():
    snap = queue(item("A", needs=["D"], claimed=True), item("D", state="done"))
    (f,) = [f for f in run(snap).findings if f.kind == "stale_needs"]
    assert f.cls == C.CLS_SKIPPED
    assert "claimed" in f.skipped


def test_narrowing_the_allow_list_turns_a_class_into_a_proposal():
    snap = queue(item("A", needs=["D"]), item("D", state="done"))
    (f,) = [f for f in run(snap, allowed=()).findings if f.kind == "stale_needs"]
    assert f.cls == C.CLS_PROPOSAL


# -- exact duplicates -----------------------------------------------------------------------


def dup_pair(**newer: Any):
    return queue(
        item("OLD", title="Fix the thing", body="Same text.", created_at="2026-10-01T00:00:00Z"),
        item(
            "NEW",
            title="fix  the THING",
            body="Same   text.",
            globs=["src/OLD.py"],
            created_at="2026-11-01T00:00:00Z",
            **newer,
        ),
    )


def test_an_exact_duplicate_of_an_older_task_is_abandoned_to_the_older_one():
    (f,) = [f for f in run(dup_pair()).findings if f.kind == "exact_duplicate"]
    assert f.cls == C.CLS_MECHANICAL
    assert f.ids == ("NEW", "OLD")
    assert f.op == {"op": "abandon", "id": "NEW", "repoint_to": "OLD"}
    assert "OLD" in f.evidence


def test_a_different_body_or_different_globs_or_needs_is_not_an_exact_duplicate():
    for change in ({"body": "other"}, {"globs": ["src/else.py"]}, {"needs": ["OLD"]}):
        snap = dup_pair()
        snap["NEW"].update(change)
        assert "exact_duplicate" not in kinds(run(snap)), change


def test_a_claimed_survivor_or_duplicate_is_skipped_with_the_reason():
    for who in ("OLD", "NEW"):
        snap = dup_pair()
        snap[who]["claimed"] = True
        (f,) = [f for f in run(snap).findings if f.kind == "exact_duplicate"]
        assert f.cls == C.CLS_SKIPPED and "claimed" in f.skipped, who


def test_two_tasks_filed_at_one_instant_are_not_provably_older():
    snap = dup_pair()
    snap["NEW"]["created_at"] = snap["OLD"]["created_at"]
    (f,) = [f for f in run(snap).findings if f.kind == "exact_duplicate"]
    assert f.cls == C.CLS_SKIPPED


def test_of_three_identical_tasks_the_oldest_survives():
    snap = dup_pair()
    snap["MID"] = item(
        "MID", title="Fix the thing", body="Same text.", globs=["src/OLD.py"],
        created_at="2026-10-15T00:00:00Z",
    )  # fmt: skip
    ops = sorted(
        (f.op["id"], f.op["repoint_to"]) for f in run(snap).findings if f.kind == "exact_duplicate"
    )
    assert ops == [("MID", "OLD"), ("NEW", "OLD")]


# -- moved globs ----------------------------------------------------------------------------


def test_a_glob_naming_a_moved_path_follows_the_recorded_rename():
    snap = queue(item("A", globs=["pkg/old.py", "docs/x.md", "pkg/dir/**"]))
    moves = [
        {"old": "pkg/old.py", "new": "pkg/new.py", "sha": "abc", "how": "rename"},
        {"old": "pkg/dir", "new": "pkg/folder", "sha": "def", "how": "move"},
    ]
    (f,) = [f for f in run(snap, moves=moves).findings if f.kind == "moved_globs"]
    assert f.cls == C.CLS_MECHANICAL
    assert f.op == {
        "op": "globs",
        "id": "A",
        "before": ["pkg/old.py", "docs/x.md", "pkg/dir/**"],
        "after": ["pkg/new.py", "docs/x.md", "pkg/folder/**"],
    }
    assert "abc" in f.evidence


def test_a_split_or_an_unavailable_record_moves_nothing():
    snap = queue(item("A", globs=["pkg/old.py"]))
    moves = [
        {"old": "pkg/old.py", "new": "pkg/a.py", "sha": "1", "how": "split"},
        {"old": "pkg/old.py", "new": "pkg/b.py", "sha": "1", "how": "split"},
        {"old": "x", "new": "y", "sha": "2", "how": "unavailable"},
    ]
    assert "moved_globs" not in kinds(run(snap, moves=moves))


def test_no_rename_record_is_said_not_silently_clean():
    rep = run(queue(item("A")), moves=[])
    assert any("no rename record" in n for n in rep.notes)


# -- wave restamp ---------------------------------------------------------------------------


def test_a_stale_wave_tag_on_an_open_task_is_mechanical_and_a_claimed_one_is_skipped():
    snap = queue(
        item("A", tags=["wave:3"]),
        item("B", tags=["wave:0"], claimed=True),
        item("P", kind="phase", globs=[], parent="", tags=["wave:2"]),
    )
    edits = [
        {"id": "A", "add_tags": ["wave:0"], "remove_tags": ["wave:3"]},
        {"id": "B", "add_tags": ["wave:1"], "remove_tags": ["wave:0"]},
        {"id": "P", "remove_tags": ["wave:2"]},  # a phase is not an incomplete task
    ]
    got = {f.ids[0]: f for f in run(snap, wave_edits=edits).findings if f.kind == "wave_restamp"}
    assert set(got) == {"A", "B"}
    assert got["A"].cls == C.CLS_MECHANICAL and got["A"].op["op"] == "tags"
    assert got["B"].cls == C.CLS_SKIPPED


# -- proposals: everything that changes intent ----------------------------------------------


def test_an_overlap_is_a_proposal_even_where_a_rule_picks_the_direction():
    snap = queue(
        item("FEAT", globs=["src/shared.py"]),
        item("fix-B1", globs=["src/shared.py"], tags=["bugfix"]),
    )
    band = lambda iid, tags: "bug" if "bugfix" in tags else ""  # noqa: E731
    rep = run(snap, band=band)
    (f,) = [f for f in rep.findings if f.kind == "overlap"]
    assert f.cls == C.CLS_PROPOSAL
    assert f.op == {"op": "needs_add", "id": "FEAT", "dep": "fix-B1"}


def test_no_proposal_kind_is_ever_mechanical():
    snap = queue(
        item("A", globs=[], needs=["B"], body="see B and DONE1", priority=100, tags=["dx"]),
        item("B"),
        item("DONE1", state="done"),
        item("C", globs=["src/B.py"]),
    )
    rep = run(
        snap, band=lambda iid, tags: "dx" if "dx" in tags else "", band_priority=lambda *a: 40
    )
    for f in rep.findings:
        assert (f.cls == C.CLS_MECHANICAL) == (f.kind in C.MECHANICAL), f
    assert {"no_globs", "stale_ref", "dx_priority", "overlap"} <= set(kinds(rep, C.CLS_PROPOSAL))


def test_a_finished_phase_is_proposed_for_completion_not_completed():
    snap = queue(item("A", state="done"), item("B", state="abandoned"))
    (f,) = [f for f in run(snap).findings if f.kind == "phase_finished"]
    assert f.cls == C.CLS_PROPOSAL and f.ids == ("P",)
    assert f.op == {"op": "complete_phase", "id": "P"}


def test_a_phase_with_an_open_task_or_none_is_not_finished():
    assert "phase_finished" not in kinds(run(queue(item("A"), item("B", state="done"))))
    assert "phase_finished" not in kinds(run(queue()))


# -- the report -----------------------------------------------------------------------------


def test_a_finding_key_is_stable_and_names_the_change():
    snap = queue(item("A", needs=["D"]), item("D", state="done"))
    a = run(snap).findings[0]
    b = run(snap).findings[0]
    assert a.key == b.key and len(a.key) == 12
    other = queue(item("A", needs=["D2"]), item("D2", state="done"))
    assert run(other).findings[0].key != a.key


def test_the_proposal_list_is_capped_per_kind_and_says_how_many_were_cut():
    items = [item(f"T{n:02d}", globs=["src/shared.py"]) for n in range(12)]
    rep = run(queue(*items), max_per_kind=5)
    assert len([f for f in rep.findings if f.kind == "overlap"]) == 5
    assert rep.counts["overlap"] == 66  # every pair is still counted
    assert any("overlap" in n and "66" in n for n in rep.notes)


def test_a_mechanical_finding_is_never_cut_by_the_cap():
    items = [item(f"T{n:02d}", needs=["D"], globs=[f"src/{n}.py"]) for n in range(12)]
    rep = run(queue(*items, item("D", state="done")), max_per_kind=3)
    assert len([f for f in rep.findings if f.kind == "stale_needs"]) == 12


def test_the_summary_counts_by_class_and_kind():
    snap = queue(item("A", needs=["D"], globs=[]), item("D", state="done"))
    rep = run(snap)
    d = rep.as_dict()
    assert d["by_class"]["mechanical"] == 1
    assert d["counts"]["stale_needs"] == 1 and d["counts"]["no_globs"] == 1
    assert d["items"] == 1


# -- over a real folded State ---------------------------------------------------------------


def test_lint_state_reads_a_folded_state_and_derives_the_waves():
    from ddflow.core.events import Event
    from ddflow.core.model import fold

    def ev(i, kind, subject, data):
        return Event(
            id=f"e{i}",
            ts=f"2026-11-0{i}T00:00:00Z",
            agent="t",
            kind=kind,
            subject=subject,
            data=data,
        )

    events = [
        ev(1, "phase.added", "P", {"title": "phase"}),
        ev(2, "task.added", "D", {"title": "done one", "phase": "P", "globs": ["a.py"]}),
        ev(3, "item.completed", "D", {"kind": "task"}),
        ev(4, "task.added", "A", {"title": "open one", "phase": "P", "needs": ["D"], "globs": ["b.py"], "tags": ["wave:7"]}),
    ]  # fmt: skip
    st: State = fold(events)
    rep = L.lint_state(st, Config())
    got = {(f.kind, f.ids) for f in rep.findings if f.cls == C.CLS_MECHANICAL}
    assert ("stale_needs", ("A", "D")) in got
    assert any(k == "wave_restamp" and ids == ("A",) for k, ids in got)


# -- the knobs ------------------------------------------------------------------------------


def test_the_config_copy_of_the_allow_list_equals_the_services_one():
    from ddflow.config_sections.roadmap import MECHANICAL_CLASSES

    assert tuple(MECHANICAL_CLASSES) == C.MECHANICAL
    assert Config().roadmap.mechanical_classes == list(C.MECHANICAL)


def test_lint_state_applies_the_configured_narrowing_and_cap():
    from ddflow.core.events import Event
    from ddflow.core.model import fold

    def ev(i, kind, subject, data):
        return Event(
            id=f"e{i}",
            ts=f"2026-11-0{i}T00:00:00Z",
            agent="t",
            kind=kind,
            subject=subject,
            data=data,
        )

    st = fold(
        [
            ev(1, "phase.added", "P", {"title": "phase"}),
            ev(2, "task.added", "D", {"title": "done one", "phase": "P", "globs": ["a.py"]}),
            ev(3, "item.completed", "D", {"kind": "task"}),
            ev(
                4,
                "task.added",
                "A",
                {"title": "open one", "phase": "P", "needs": ["D"], "globs": ["b.py"]},
            ),
        ]
    )
    cfg = Config()
    cfg.roadmap.mechanical_classes = []
    rep = L.lint_state(st, cfg)
    (f,) = [f for f in rep.findings if f.kind == "stale_needs"]
    assert f.cls == C.CLS_PROPOSAL


# -- the surface ----------------------------------------------------------------------------


def _filed(repo):
    from conftest import run_cli

    run_cli(repo, "init")
    run_cli(repo, "phase", "add", "P", "--title", "phase")
    run_cli(repo, "task", "add", "D", "--phase", "P", "--title", "done one", "--globs", "a.py")
    run_cli(
        repo,
        "task",
        "add",
        "A",
        "--phase",
        "P",
        "--title",
        "open one",
        "--needs",
        "D",
        "--globs",
        "b.py",
    )
    from ddflow.infra.log import EventLog

    EventLog(repo, "x").append("item.completed", "D", {"kind": "task"})


def test_the_cli_reports_and_writes_nothing(repo):
    import json

    from conftest import run_cli

    _filed(repo)
    code, out, err = run_cli(repo, "--json", "roadmap", "review", "lint")
    assert code == 0, err
    body = json.loads(out)
    assert body["by_class"]["mechanical"] >= 1
    assert any(f["kind"] == "stale_needs" and f["ids"] == ["A", "D"] for f in body["findings"])
    code, text, _e = run_cli(repo, "roadmap", "review")  # lint is the default
    assert code == 0
    assert "mechanical (" in text and "stale_needs  A D" in text
    # still stale: lint changed nothing
    code, out, _e = run_cli(repo, "--json", "show", "A")
    assert json.loads(out)["needs"] == ["D"]


def test_the_mcp_action_is_a_member_of_the_view_family_not_a_new_tool():
    from ddflow.surfaces.tools.families import FAMILIES

    assert FAMILIES["ddflow_view"].members["roadmap"] == "ddflow_roadmap_review"


# -- review findings (kimi-k3, RR-lint) -----------------------------------------------------


def test_the_most_specific_rename_wins_whatever_the_record_order():
    snap = queue(item("A", globs=["pkg/sub/mod.py"]))
    a = {"old": "pkg", "new": "pkg2", "sha": "1", "how": "move"}
    b = {"old": "pkg/sub", "new": "lib", "sha": "2", "how": "move"}
    for moves in ([a, b], [b, a]):
        (f,) = [f for f in run(snap, moves=moves).findings if f.kind == "moved_globs"]
        assert f.op["after"] == ["lib/mod.py"], moves


def test_a_split_recorded_with_a_list_of_destinations_poisons_the_path():
    snap = queue(item("A", globs=["a/x.py"]))
    moves = [
        {"old": "a/x.py", "new": ["a/y.py", "a/z.py"], "sha": "1", "how": "split"},
        {"old": "a/x.py", "new": "a/y.py", "sha": "2", "how": "move"},
    ]
    assert "moved_globs" not in kinds(run(snap, moves=moves))


def test_the_no_rename_note_is_only_said_when_that_class_ran():
    snap = queue(item("A"))
    assert not any("rename" in n for n in run(snap, allowed=("stale_needs",)).notes)
    assert any("rename" in n for n in run(snap).notes)


def test_a_malformed_limit_is_refused_not_raised(repo):
    from ddflow.api.roadmap import review

    out = review(repo, {"limit": "abc"})
    assert out.exit == 3 and "limit" in out.reason


def test_a_finding_cannot_be_built_with_a_class_its_kind_forbids():
    import pytest

    with pytest.raises(ValueError):
        C.Finding("overlap", C.CLS_MECHANICAL, ("A", "B"), "x")
    with pytest.raises(ValueError):
        C.Finding("stale_needs", "maybe", ("A", "B"), "x")
    C.Finding("stale_needs", C.CLS_MECHANICAL, ("A", "B"), "x")  # on the list: fine


def test_limit_zero_lists_every_row_and_a_negative_limit_is_refused(repo):
    from ddflow.api.roadmap import review
    from ddflow.surfaces.declared.roadmap import _text

    _filed(repo)
    full = review(repo, {"limit": 0})
    one = review(repo, {"limit": 1})
    assert full.exit == 0 and "more (--limit 0" not in _text(full, {})
    assert "stale_needs" in _text(one, {})
    assert review(repo, {"limit": -1}).exit == 3


def test_a_cycle_or_self_nesting_rename_reports_no_move():
    snap = queue(item("A", globs=["a/x.py"]))
    cycle = [
        {"old": "a", "new": "b", "sha": "1", "how": "move"},
        {"old": "b", "new": "a", "sha": "2", "how": "move"},
    ]
    nest = [{"old": "a", "new": "a/b", "sha": "3", "how": "move"}]
    assert "moved_globs" not in kinds(run(snap, moves=cycle))
    assert "moved_globs" not in kinds(run(snap, moves=nest))


def test_a_float_or_boolean_limit_is_refused_and_a_numeric_string_is_taken(repo):
    from ddflow.api.roadmap import review

    assert review(repo, {"limit": 2.9}).exit == 3
    assert review(repo, {"limit": True}).exit == 3
    for bad in ("--2", "---5", "9" * 5000, "\u00b2", "2.5", "", "abc"):
        assert review(repo, {"limit": bad}).exit == 3, bad
    _filed(repo)
    assert review(repo, {"limit": "2"}).data["limit"] == 2
