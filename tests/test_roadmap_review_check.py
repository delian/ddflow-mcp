"""Mechanical validation of review findings (RR-check, D-roadmap-review-modes).

A findings file comes from the deterministic lint or from an agent reviewer. The check refuses what
could do harm before anything is filed or applied: unknown or closed ids, a finding that claims to
be mechanical but is not on the allow-list, a mechanical change to a claimed item, a fix/DX task
made to wait for a feature, a cycle (with ALL proposed edges together), an edge to a task nothing
may wait for, an abandon whose own reason says not to, a stale finding, and a proposal already
filed. Pure: the snapshot and the open proposal keys are inputs.
"""

from __future__ import annotations

import json
from typing import Any

from ddflow.services.roadmap_review import check as K
from ddflow.services.roadmap_review import classes as C
from ddflow.services.roadmap_review import lint as L
from ddflow.services.roadmap_review import snapshot as S


def item(iid: str, **kw: Any) -> dict[str, Any]:
    d: dict[str, Any] = {
        "id": iid,
        "kind": "task",
        "state": "open",
        "title": f"title of {iid}",
        "body": "",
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
    snap.setdefault("P", item("P", kind="phase", globs=[], parent=""))
    return snap


def f(kind: str, ids: list[str], op: dict | None, cls: str = "proposal", **kw: Any) -> dict:
    return {"kind": kind, "class": cls, "ids": ids, "op": op, "detail": kw.pop("detail", "x"), **kw}


def edge(later: str, earlier: str) -> dict:
    return f("overlap", [later, earlier], {"op": "needs_add", "id": later, "dep": earlier})


def check(findings, snap, **kw):
    return K.check(findings, snap, **kw)


def codes(report) -> list[str]:
    return sorted(p.code for p in report.problems)


BAND = lambda iid, tags: "bug" if "bugfix" in tags else ""  # noqa: E731


# -- what is clean ----------------------------------------------------------------------------


def test_the_lints_own_findings_check_clean():
    snap = queue(
        item("A", needs=["D"]),
        item("D", state="done"),
        item("B", globs=["src/shared.py"]),
        item("C", globs=["src/shared.py"]),
    )
    rep = L.lint(snap, scope=S.scope(snap), wave_edits=[{"id": "A", "add_tags": ["wave:0"]}])
    out = check([x.as_dict() for x in rep.findings], snap)
    assert out.clean, out.problems
    assert len(out.accepted) == len(rep.findings)


def test_a_wellformed_edge_is_accepted():
    out = check([edge("B", "A")], queue(item("A"), item("B")))
    assert out.clean and len(out.accepted) == 1


# -- ids ------------------------------------------------------------------------------------------


def test_an_unknown_id_and_a_closed_target_are_refused():
    snap = queue(item("A"), item("DONE", state="done"))
    out = check([edge("A", "NOPE"), edge("A", "DONE"), edge("DONE", "A")], snap)
    assert codes(out) == ["closed_id", "closed_id", "unknown_id"]


def test_a_need_on_a_closed_or_missing_item_is_just_what_a_stale_need_removal_names():
    snap = queue(item("A", needs=["DONE", "GONE"]), item("DONE", state="done"))
    fs = [
        f("stale_needs", ["A", d], {"op": "needs_remove", "id": "A", "dep": d}, cls="mechanical")
        for d in ("DONE", "GONE")
    ]
    assert check(fs, snap).clean


# -- the allow-list -------------------------------------------------------------------------------


def test_a_finding_claiming_to_be_mechanical_off_the_allow_list_is_refused_and_kept_as_a_proposal():
    snap = queue(item("A"), item("B"))
    bad = f("overlap", ["B", "A"], {"op": "needs_add", "id": "B", "dep": "A"}, cls="mechanical")
    out = check([bad], snap)
    assert codes(out) == ["not_mechanical"]
    assert [x["class"] for x in out.accepted] == ["proposal"]
    assert out.downgraded and out.downgraded[0]["kind"] == "overlap"


def test_a_narrowed_allow_list_refuses_a_class_it_dropped():
    snap = queue(item("A", needs=["D"]), item("D", state="done"))
    fs = [
        f(
            "stale_needs",
            ["A", "D"],
            {"op": "needs_remove", "id": "A", "dep": "D"},
            cls="mechanical",
        )
    ]
    assert check(fs, snap).clean
    assert codes(check(fs, snap, allowed=())) == ["not_mechanical"]


def test_a_mechanical_change_to_a_claimed_item_is_refused():
    snap = queue(item("A", needs=["D"], claimed=True), item("D", state="done"))
    fs = [
        f(
            "stale_needs",
            ["A", "D"],
            {"op": "needs_remove", "id": "A", "dep": "D"},
            cls="mechanical",
        )
    ]
    assert codes(check(fs, snap)) == ["claimed"]


def test_a_merge_or_abandon_of_a_claimed_item_is_refused_even_as_a_proposal():
    snap = queue(item("OLD"), item("NEW", claimed=True))
    ab = f("exact_duplicate", ["NEW", "OLD"], {"op": "abandon", "id": "NEW", "repoint_to": "OLD"})
    assert codes(check([ab], snap)) == ["claimed"]
    snap = queue(item("OLD", claimed=True), item("NEW"))
    assert codes(check([ab], snap)) == ["claimed"]


# -- edges ------------------------------------------------------------------------------------------


def test_a_fix_task_is_never_made_to_wait_for_a_feature():
    snap = queue(item("fix-B1", tags=["bugfix"]), item("FEAT"))
    assert codes(check([edge("fix-B1", "FEAT")], snap, band=BAND)) == ["fix_to_feature"]
    assert check([edge("FEAT", "fix-B1")], snap, band=BAND).clean


def test_an_edge_to_a_task_nothing_may_wait_for_is_refused():
    snap = queue(item("A"), item("DEC", tags=["decide"]), item("OPT", tags=["no-auto-order"]))
    assert codes(check([edge("A", "DEC"), edge("A", "OPT")], snap)) == ["ineligible", "ineligible"]


def test_all_proposed_edges_together_must_not_make_a_cycle():
    snap = queue(item("A"), item("B"), item("C"))
    out = check([edge("A", "B"), edge("B", "C"), edge("C", "A")], snap)
    assert codes(out) == ["cycle"]
    assert out.problems[0].index == 2  # the edge that closes it; the earlier two stay valid
    assert len(out.accepted) == 2


def test_an_edge_that_closes_a_cycle_with_the_existing_graph_is_refused():
    snap = queue(item("A", needs=["B"]), item("B"))
    assert codes(check([edge("B", "A")], snap)) == ["cycle"]


def test_an_edge_that_already_holds_is_a_stale_finding():
    snap = queue(item("A", needs=["B"]), item("B"))
    assert codes(check([edge("A", "B")], snap)) == ["changed"]


# -- abandon ----------------------------------------------------------------------------------------


def test_a_stale_finding_whose_reason_says_not_to_abandon_is_refused():
    snap = queue(item("T"))
    for why in (
        "do not abandon: still referenced",
        "Never abandon this one",
        "Verdict: don't abandon it",
    ):
        ab = f("obsolete", ["T"], {"op": "abandon", "id": "T"}, detail="landed", evidence=why)
        assert codes(check([ab], snap)) == ["do_not_abandon"], why
    ok = f("obsolete", ["T"], {"op": "abandon", "id": "T"}, evidence="added by commit abc1234")
    assert check([ok], snap).clean


# -- staleness --------------------------------------------------------------------------------------


def test_a_finding_about_a_state_that_no_longer_holds_is_refused_as_changed():
    snap = queue(item("A", needs=[]), item("D", state="done"), item("B", globs=["new.py"]))
    stale_need = f(
        "stale_needs", ["A", "D"], {"op": "needs_remove", "id": "A", "dep": "D"}, cls="mechanical"
    )
    moved = f(
        "moved_globs", ["B"],
        {"op": "globs", "id": "B", "before": ["old.py"], "after": ["x.py"]}, cls="mechanical",
    )  # fmt: skip
    assert codes(check([stale_need, moved], snap)) == ["changed", "changed"]


# -- already filed ----------------------------------------------------------------------------------


def test_a_proposal_already_open_is_dropped_not_filed_twice():
    snap = queue(item("A"), item("B"))
    one = edge("B", "A")
    key = C.key_of(one["kind"], one["ids"], one["op"])
    out = check([one, edge("B", "A")], snap, open_keys=frozenset({key}))
    assert out.clean and not out.accepted
    assert [d["reason"] for d in out.dropped] == ["already an open proposal"] * 2


def test_the_same_finding_twice_in_one_file_is_kept_once():
    out = check([edge("B", "A"), edge("B", "A")], queue(item("A"), item("B")))
    assert out.clean and len(out.accepted) == 1 and len(out.dropped) == 1


def test_proposals_over_the_cap_are_dropped_with_the_reason():
    snap = queue(*[item(f"T{n}") for n in range(6)])
    fs = [edge(f"T{n}", f"T{n - 1}") for n in range(1, 6)]
    out = check(fs, snap, max_per_kind=2)
    assert len(out.accepted) == 2
    assert sum(1 for d in out.dropped if "cap" in d["reason"]) == 3


# -- schema -----------------------------------------------------------------------------------------


def test_malformed_findings_are_refused_by_name():
    snap = queue(item("A"))
    bad = [
        "not a dict",
        {"ids": ["A"]},  # no kind
        {"kind": "x", "ids": "A", "class": "proposal"},  # ids not a list
        {"kind": "x", "ids": ["A"], "class": "weird"},
        {"kind": "x", "ids": ["A"], "class": "proposal", "op": {"op": "format_disk", "id": "A"}},
        {"kind": "x", "ids": ["A"], "class": "proposal", "op": {"op": "needs_add", "id": "A"}},
        {"kind": "x", "ids": ["A"], "class": "proposal", "op": {"op": "abandon", "id": "ZZ"}},
    ]
    out = check(bad, snap)
    assert codes(out) == ["schema"] * len(bad)
    assert [p.index for p in out.problems] == list(range(len(bad)))


def test_an_op_field_of_the_wrong_type_is_a_schema_problem_not_a_crash():
    """An agent writes the findings file: a list where a string belongs (an unhashable `dep`), a
    number where a list belongs (`before`) must be refused by name, never raise."""
    snap = queue(item("A", globs=["a/*"]), item("B"))
    ops = [
        {"op": "needs_remove", "id": "A", "dep": ["x"]},
        {"op": "needs_add", "id": "A", "dep": 5},
        {"op": "globs", "id": "A", "before": 5, "after": []},
        {"op": "globs", "id": "A", "before": ["a/*"], "after": "b/*"},
        {"op": "priority", "id": "A", "priority": "high"},
        {"op": "priority", "id": "A", "priority": True},
        {"op": "abandon", "id": "A", "repoint_to": ["B"]},
        {"op": "tags", "id": "A", "add_tags": "x"},
    ]
    bad = [{"kind": "x", "ids": ["A"], "class": "proposal", "op": op} for op in ops]
    out = check(bad, snap)
    assert codes(out) == ["schema"] * len(bad)


def test_a_findings_document_is_a_list_or_an_object_with_findings():
    assert K.findings_of([{"a": 1}]) == [{"a": 1}]
    assert K.findings_of({"findings": [{"a": 1}], "items": 3}) == [{"a": 1}]
    for junk in ("x", 3, None, {"findings": "no"}):
        try:
            K.findings_of(junk)
        except ValueError:
            continue
        raise AssertionError(junk)


def test_the_report_names_each_problem_with_its_finding_and_a_count_by_code():
    out = check([edge("A", "NOPE")], queue(item("A")))
    d = out.as_dict()
    assert d["clean"] is False and d["checked"] == 1
    assert d["by_code"] == {"unknown_id": 1}
    assert d["problems"][0]["index"] == 0 and d["problems"][0]["key"]


# -- the surface ------------------------------------------------------------------------------------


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


def test_the_cli_checks_a_file_and_exits_1_with_the_problems(repo, tmp_path):
    from conftest import run_cli

    _filed(repo)
    path = tmp_path / "findings.json"
    path.write_text(json.dumps([edge("A", "NOPE")]))
    code, out, err = run_cli(repo, "--json", "roadmap", "review", "check", str(path))
    assert code == 1, err
    body = json.loads(out)
    assert body["by_code"] == {"unknown_id": 1}
    code, text, _e = run_cli(repo, "roadmap", "review", "check", str(path))
    assert code == 1 and "unknown_id" in text


def test_the_cli_checks_clean_findings_and_the_lints_own_by_default(repo, tmp_path):
    from conftest import run_cli

    _filed(repo)
    code, out, _e = run_cli(repo, "--json", "roadmap", "review", "lint")
    path = tmp_path / "lint.json"
    path.write_text(out)  # `lint --json` is a findings document
    code, out, err = run_cli(repo, "roadmap", "review", "check", str(path))
    assert code == 0, out + err
    code, out, err = run_cli(repo, "roadmap", "review", "check")  # no file: the lint's own
    assert code == 0, out + err


def test_an_unreadable_findings_file_is_a_failure_not_a_pass(repo, tmp_path):
    from conftest import run_cli

    _filed(repo)
    code, _o, err = run_cli(repo, "roadmap", "review", "check", str(tmp_path / "missing.json"))
    assert code != 0
    bad = tmp_path / "bad.json"
    bad.write_text("{not json")
    code, out, err = run_cli(repo, "roadmap", "review", "check", str(bad))
    assert code != 0 and "json" in (out + err).lower()


# -- proposals already open, and bounded reading -------------------------------------------------


def test_open_keys_reads_only_open_proposal_records_by_their_rrkey_tag():
    from ddflow.core.defs import DefRecord
    from ddflow.core.model import State
    from ddflow.services.roadmap_review import proposals as PR

    st = State()

    def rec(rid, kind="proposal", **fields):
        st.defs[f"{kind}:{rid}"] = DefRecord(kind=kind, id=rid, fields=fields)

    rec("p1", state="open", tags=["roadmap-review", "rrkey:aaa111"])
    rec("p2", state="accepted", tags=["rrkey:bbb222"])
    rec("p3", tags=["rrkey:ccc333"])  # no state yet: open
    rec("p4", state="open", tags=["other"])
    rec("n1", kind="note", state="open", tags=["rrkey:ddd444"])
    assert PR.open_keys(st) == {"aaa111", "ccc333"}


def test_a_findings_file_over_the_cap_is_refused_by_name_not_read(repo, tmp_path):
    from conftest import run_cli

    _filed(repo)
    (repo / ".ddflow" / "config.toml").write_text("[roadmap]\ncheck_max_bytes = 10\n")
    path = tmp_path / "big.json"
    path.write_text(json.dumps([edge("A", "D")] * 5))
    code, out, err = run_cli(repo, "roadmap", "review", "check", str(path))
    assert code != 0 and "check_max_bytes" in out + err


def test_check_writes_nothing(repo, tmp_path):
    from conftest import run_cli

    _filed(repo)
    before = sorted(p.read_bytes() for p in (repo / ".ddflow" / "events").glob("*.jsonl"))
    path = tmp_path / "f.json"
    path.write_text(json.dumps([edge("A", "NOPE")]))
    assert run_cli(repo, "roadmap", "review", "check", str(path))[0] == 1  # it ran, and refused
    assert run_cli(repo, "roadmap", "review", "check")[0] == 0
    assert sorted(p.read_bytes() for p in (repo / ".ddflow" / "events").glob("*.jsonl")) == before


def test_a_reason_that_merely_contains_not_stale_or_keep_may_argue_for_abandoning():
    snap = queue(item("T"))
    for why in (
        "The task is not stale, it is simply wrong: the API was deleted, so abandon it",
        "We cannot keep it in the queue; the feature was cut",
        "The upstream API was deleted; there is no reason not to abandon this task",
        "we never abandon work without cause, and the cause here is decisive",
        "The prior cleanup does not abandon the obsolete task; abandon it in this pass",
    ):
        ab = f("obsolete", ["T"], {"op": "abandon", "id": "T"}, evidence=why)
        assert check([ab], snap).clean, why


def test_a_stale_need_removal_on_a_still_open_dependency_is_refused_even_when_it_is_claimed():
    snap = queue(item("T1", needs=["D1"]), item("D1", claimed=True))
    fs = [
        f(
            "stale_needs",
            ["T1", "D1"],
            {"op": "needs_remove", "id": "T1", "dep": "D1"},
            cls="mechanical",
        )
    ]
    assert codes(check(fs, snap)) == ["changed"]


def test_an_unreadable_shape_of_file_is_refused_not_crashed(repo, tmp_path):
    import os

    from conftest import run_cli

    _filed(repo)
    deep = tmp_path / "deep.json"
    deep.write_text("[" * 200000 + "]" * 200000)
    code, out, err = run_cli(repo, "roadmap", "review", "check", str(deep))
    # a refusal either way, never a traceback: where the interpreter's json parser survives the
    # nesting, the document is a list of lists and the findings fail their schema instead
    assert code == 1 and ("findings document" in out + err or "schema" in out + err)
    fifo = tmp_path / "fifo.json"
    os.mkfifo(fifo)
    code, out, err = run_cli(repo, "roadmap", "review", "check", str(fifo))
    assert code == 1 and "regular file" in out + err
