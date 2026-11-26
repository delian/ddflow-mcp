"""`ddflow tree`: the dependency tree of phases, tasks and bugs (DX-tree-command).

The core (`core/depstree.py`) is a pure function over the folded state and the scheduler's own
blocker projection; the renderers (`services/tree_render.py`) are pure functions of its result.
"""

from __future__ import annotations

import json

from ddflow.core import depstree as DT
from ddflow.core.model import ABANDONED, DONE, RUNNING, State
from ddflow.core.records import Bug, Item
from ddflow.services import tree_render as TR


def _item(st: State, iid: str, kind="task", **kw) -> Item:
    it = Item(id=iid, kind=kind, title=kw.pop("title", iid.lower()), **kw)
    st.items[iid] = it
    return it


def _fixture() -> State:
    st = State()
    _item(st, "P1", "phase")
    _item(st, "P2", "phase", needs=["P1"])
    _item(st, "A", parent="P1", state=DONE)
    _item(st, "B", parent="P1", needs=["A"])
    _item(st, "C", parent="P1", needs=["B", "A"])
    _item(st, "D", parent="P2", needs=["C", "B"], tags=["wave:2"])
    _item(st, "X", parent="P2", needs=["Y"])  # a cycle: X -> Y -> X
    _item(st, "Y", parent="P2", needs=["X"])
    _item(st, "R", parent="P2", state=RUNNING)
    _item(st, "G", parent="P2", needs=["GONE"])  # a need that is not in the queue
    st.bugs["B1"] = Bug(id="B1", item="C", summary="c breaks", severity="high", fix_task="B")
    st.bugs["B2"] = Bug(id="B2", summary="fixed one", severity="low", fix_task="B", fixed_at="t")
    return st


STATUS = {
    "B": DT.Status("ready"),
    "C": DT.Status("blocked", ("B",)),
    "D": DT.Status("blocked", ("C", "B")),
    "X": DT.Status("blocked", ("Y",)),
    "Y": DT.Status("blocked", ("X",)),
    "R": DT.Status("running", (), "held by agent-a"),
    "G": DT.Status("blocked", ("GONE",)),
}


def _tree(**kw) -> DT.Tree:
    return DT.build(_fixture(), STATUS, DT.Opts(**kw))


def _text(**kw) -> list[str]:
    return TR.text(_tree(**kw)).splitlines()


# ---- the views -----------------------------------------------------------------------------


def test_the_default_view_lists_the_open_phases_with_their_counts_and_needs():
    lines = _text()
    assert lines[0].startswith("P1 ") and "[phase]" in lines[0]
    assert "open 2" in lines[0] and "done 1" in lines[0]
    assert "needs P1" in lines[1] and lines[1].startswith("P2 ")
    assert "running 1" in lines[1] and "blocked 4" in lines[1]


def test_a_phase_lists_its_tasks_with_state_needs_and_the_bug_under_its_fix_task():
    lines = _text(phase="P1")
    joined = "\n".join(lines)
    assert "A  [done]" in joined and "B  [ready]" in joined
    assert "C  [blocked]" in joined and "waits for B" in joined
    b = next(i for i, ln in enumerate(lines) if ln.lstrip().startswith("B "))
    assert lines[b + 1].lstrip().startswith("B1 ") and "[bug high]" in lines[b + 1]
    assert "B2" not in joined  # a fixed bug is not shown


def test_no_bugs_drops_the_bug_rows():
    assert "B1" not in "\n".join(_text(phase="P1", bugs=False))


def test_up_shows_what_an_item_waits_for_with_the_blocker_state():
    lines = _text(item="D", up=True)
    assert lines[0].startswith("D  [blocked]")
    body = "\n".join(lines)
    assert "C  [blocked]" in body and "B  [ready]" in body and "A  [done]" in body


def test_down_shows_what_waits_for_an_item_through_the_reverse_needs():
    lines = _text(item="A", down=True)
    ids = [ln.strip().lstrip("- ").split()[0] for ln in lines]
    assert ids[0] == "A" and {"B", "C"} <= set(ids) and "D" in ids


def test_a_shared_subtree_is_printed_once_and_referenced():
    lines = _text(item="D", up=True)
    assert sum(1 for ln in lines if ln.strip().lstrip("- ").startswith("B ")) == 2
    assert sum(1 for ln in lines if "(see above)" in ln) >= 1


def test_a_cycle_is_marked_once_and_not_followed():
    lines = _text(item="X", up=True)
    assert sum("(cycle)" in ln for ln in lines) == 1


def test_a_need_that_is_not_in_the_queue_is_shown_as_missing():
    assert any("GONE" in ln and "(missing)" in ln for ln in _text(item="G", up=True))


def test_depth_cuts_the_walk_and_the_row_says_how_much_it_hid():
    lines = _text(item="D", up=True, depth=1)
    assert not any(ln.strip().lstrip("- ").startswith("A ") for ln in lines)
    assert any("more below" in ln and "--depth" in ln for ln in lines)


def test_critical_is_the_longest_chain_of_open_work():
    lines = _text(item="D", critical=True)
    ids = [ln.strip().lstrip("- ").split()[0] for ln in lines]
    assert ids[:3] == ["D", "C", "B"] and "A" not in ids  # A is done: not on the open chain


def test_critical_without_an_item_finds_the_longest_open_chain_of_the_queue():
    ids = [ln.strip().lstrip("- ").split()[0] for ln in _text(critical=True)]
    assert ids[:3] == ["D", "C", "B"]


def test_filters_by_state_tag_and_wave():
    only_blocked = _text(phase="P2", states=("blocked",), bugs=False)
    assert all("[blocked]" in ln for ln in only_blocked)
    assert [ln.split()[0] for ln in _text(phase="P2", wave=2)] == ["D"]
    assert [ln.split()[0] for ln in _text(phase="P2", tag="wave:2")] == ["D"]


# ---- bounds --------------------------------------------------------------------------------


def test_rows_are_bounded_and_the_last_line_names_the_narrowing_flag():
    tree = _tree(phase="P2", max_rows=2)
    assert len(tree.rows) == 2 and tree.truncated >= 1
    last = TR.text(tree).splitlines()[-1]
    assert "more row(s)" in last and "--item" in last and "--max-rows" in last


# ---- renderers -----------------------------------------------------------------------------


def test_json_has_a_stable_shape():
    body = TR.as_json(_tree(item="D", up=True))
    assert set(body) == {"view", "root", "rows", "truncated", "hint", "total"}
    row = body["rows"][0]
    assert set(row) == {
        "id",
        "kind",
        "title",
        "state",
        "status",
        "depth",
        "waiting_on",
        "mark",
        "note",
    }
    assert row["id"] == "D" and row["status"] == "blocked" and row["waiting_on"] == ["C", "B"]
    json.dumps(body)


def test_mermaid_is_a_graph_with_one_node_per_item_and_an_edge_per_need():
    out = TR.mermaid(_tree(item="D", up=True)).splitlines()
    assert out[0] == "graph TD"
    nodes = [ln for ln in out if "[" in ln and "-->" not in ln]
    edges = [ln for ln in out if "-->" in ln]
    assert len({n.split("[")[0].strip() for n in nodes}) == len(nodes) >= 4
    assert any(ln.strip() == "D --> C" for ln in edges)
    assert all(ln.startswith(("graph", "  ")) for ln in out)


def test_an_abandoned_task_reads_as_done_work_and_a_removed_one_is_not_listed():
    st = _fixture()
    st.items["B"].state = ABANDONED
    st.items["C"].removed = True
    ids = [r.id for r in DT.build(st, STATUS, DT.Opts(phase="P1", bugs=False)).rows]
    assert "C" not in ids and "B" in ids
    assert DT.build(st, STATUS, DT.Opts(phase="P1", bugs=False)).rows[1].status == "done"


def test_the_core_reads_nothing_and_changes_nothing():
    st = _fixture()
    before = {k: (tuple(v.needs), v.state) for k, v in st.items.items()}
    DT.build(st, STATUS, DT.Opts(item="D", up=True, down=True))
    assert before == {k: (tuple(v.needs), v.state) for k, v in st.items.items()}


def test_a_node_cut_at_the_depth_is_not_marked_as_printed_above():
    st = State()
    for iid, needs in (
        ("R", ["A", "B"]),
        ("A", ["C"]),
        ("C", ["W"]),
        ("B", ["W"]),
        ("W", ["V"]),
        ("V", []),
    ):
        _item(st, iid, needs=needs)
    rows = DT.build(st, {}, DT.Opts(item="R", up=True, depth=3)).rows
    w = [r for r in rows if r.id == "W"]
    assert w[0].mark == "+1" and w[1].mark == ""  # cut first, then reached nearer: expanded
    assert "V" in [r.id for r in rows]  # not hidden behind a "see above"


def test_the_phase_headline_counts_a_task_labelled_open_once():
    st = State()
    _item(st, "P", "phase")
    _item(st, "T", parent="P")
    row = DT.build(st, {}, DT.Opts()).rows[0]
    assert "open 1" in row.note and "open 2" not in row.note


def test_critical_of_an_item_in_a_cycle_or_not_open_is_its_own_row_never_another_chain():
    st = State()
    for iid, needs in (
        ("A", ["B"]),
        ("B", ["A"]),
        ("C", ["A"]),
        ("D", ["E"]),
        ("E", ["F"]),
        ("F", []),
    ):
        _item(st, iid, needs=needs)
    assert [r.id for r in DT.build(st, {}, DT.Opts(item="C", critical=True)).rows] == ["C"]
    assert [r.id for r in DT.build(st, {}, DT.Opts(item="D", critical=True)).rows] == [
        "D",
        "E",
        "F",
    ]


def test_up_and_down_together_print_a_node_reached_both_ways_once():
    st = State()
    _item(st, "A", needs=["B"])
    _item(st, "B", needs=["A"])
    tree = DT.build(st, {}, DT.Opts(item="A", up=True, down=True))
    assert tree.direction == "both"
    assert [r.id for r in tree.rows if r.mark == ""] == ["A", "B"]


def test_up_and_down_together_hide_nothing_below_a_node_on_a_cycle():
    st = State()
    _item(st, "R", needs=["X"])
    _item(st, "X", needs=["R"])
    _item(st, "Y", needs=["X"])
    ids = [r.id for r in DT.build(st, {}, DT.Opts(item="R", up=True, down=True)).rows]
    assert "Y" in ids


def test_a_cap_held_item_is_held_not_blocked_on_every_item_in_flight():
    """Btree-cap-waits-for: the scheduler lists every item in flight as the `waiting_on` of an
    item the parallelism cap holds back (so a waiter registers against any release); the tree
    must not print that as a dependency, nor count it as blocked in the phase headline."""
    from ddflow.core.schedule._readiness import Blocked, Plan

    st = State()
    _item(st, "P", "phase")
    run = _item(st, "RUN", parent="P", state=RUNNING)
    _item(st, "NEED", parent="P")
    _item(
        st, "HELD", parent="P", title="a task"
    )  # no open need: only the cap (1, taken by RUN) holds it
    _item(st, "DEP", parent="P", needs=["NEED"])
    cap = "parallelism cap reached (max_parallel_tasks=1); 1 in flight"
    plan = Plan(
        running=[run],
        blocked=[
            Blocked("NEED", "state", cap, ["RUN"]),
            Blocked("HELD", "state", cap, ["RUN"]),
            Blocked("DEP", "deps", "NEED is open", ["NEED"]),
        ],
        capped=["NEED", "HELD"],
        cap_note="the parallelism cap (max_parallel_tasks=1)",
    )
    status = DT.statuses(plan)
    tree = DT.build(st, status, DT.Opts(phase="P"))
    lines = {ln.split()[0]: ln for ln in TR.text(tree).splitlines()}
    assert "waits for RUN" not in lines["HELD"] and "[blocked]" not in lines["HELD"]
    assert "[held]" in lines["HELD"] and "cap" in lines["HELD"]
    assert "[blocked]" in lines["DEP"] and "waits for NEED" in lines["DEP"]
    rows = {r["id"]: r for r in TR.as_json(tree)["rows"]}
    assert rows["HELD"]["status"] == "held" and rows["HELD"]["waiting_on"] == []
    assert rows["DEP"]["waiting_on"] == ["NEED"]
    graph = TR.mermaid(tree)
    assert "HELD --> RUN" not in graph and "DEP --> NEED" in graph
    head = TR.text(DT.build(st, status, DT.Opts())).splitlines()[0]
    assert "blocked 1" in head and "held 2" in head
    assert DT.build(st, status, DT.Opts(phase="P", states=("held",))).rows[0].id == "NEED"
