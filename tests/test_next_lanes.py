"""Conflict-free lane planning on `ddflow next` (NX-next-lanes): `--related ITEM`,
`--independent-of ITEM[,ITEM]` and `--lanes N [--per-lane K]`.

One pure engine (`core.schedule.lanes_plan`) over the folded state and the scheduler's ready
set; read only, zero events. Items that depend on each other or write the same files go to ONE
lane in dependency order; independent groups spread across lanes in the optimizer's order. Hub
files (`[lease] shared_globs`, `[next] shared_ok_globs`) never join two items, and an item
whose files a live lease holds is left out and named.
"""

from __future__ import annotations

import json
import random
from pathlib import Path

import pytest
from conftest import run_cli

from ddflow.config import Config
from ddflow.core.model import RUNNING, State
from ddflow.core.model import Item as QItem
from ddflow.core.records.items import Lease
from ddflow.core.schedule import lanes_plan as LP


def _it(iid, *, needs=(), globs=None, **kw):
    return QItem(
        id=iid,
        kind=kw.pop("kind", "task"),
        title=f"t {iid}",
        needs=list(needs),
        globs=[f"own/{iid}.py"] if globs is None else list(globs),
        **kw,
    )


def _state(*items):
    st = State()
    for it in items:
        st.items[it.id] = it
    return st


def _hub_cfg(*hub):
    cfg = Config()
    cfg.next.shared_ok_globs = list(hub)
    return cfg


def _ids(rows):
    return [r["id"] for r in rows]


# -- (a) --related ---------------------------------------------------------------------------


def _web():
    """T is the item asked about. D needs T, E needs D (transitively after T), T needs U,
    G writes T's files, C is unrelated."""
    return _state(
        _it("T", needs=["U"], globs=["src/t/**"]),
        _it("U", globs=["src/u.py"]),
        _it("D", needs=["T"]),
        _it("E", needs=["D"]),
        _it("G", globs=["src/t/g.py"]),
        _it("C", globs=["src/c.py"]),
    )


def test_related_returns_dependents_prerequisites_and_glob_sharers_not_the_unrelated():
    st = _web()
    pool = ["U", "G", "C", "D", "E"]
    status = {"U": "ready", "G": "ready", "C": "ready", "D": "blocked:deps", "E": "blocked:deps"}
    got = LP.related(st, Config(), "T", pool, status)
    assert _ids(got["rows"]) == ["U", "G", "D", "E"], got
    why = {r["id"]: r["relation"] for r in got["rows"]}
    assert why["U"] == ["needed_by:T"]
    assert why["D"] == ["needs:T"]
    assert why["E"] == ["needs:T via D"]
    assert why["G"] == ["globs:src/t/g.py<>src/t/**"]
    assert {r["id"]: r["status"] for r in got["rows"]}["D"] == "blocked:deps"


def test_related_of_an_unknown_item_is_refused_by_the_core():
    with pytest.raises(KeyError):
        LP.related(_web(), Config(), "NOPE", [], {})


# -- (b) --independent-of --------------------------------------------------------------------


def test_independent_of_excludes_dependency_paths_both_ways_and_glob_overlap():
    st = _web()
    got = LP.independent_of(st, Config(), ["T"], ["U", "G", "C", "D", "E"], live={}, agent="me")
    assert _ids(got["rows"]) == ["C"], got
    why = {r["id"]: r["why"] for r in got["excluded"]}
    assert why["U"].startswith("dependency: T needs U")
    assert why["D"].startswith("dependency: D needs T")
    assert why["E"].startswith("dependency: E needs T")
    assert why["G"] == "globs overlap T (src/t/g.py vs src/t/**)"


def test_independent_of_several_targets_and_a_live_lease():
    st = _web()
    st.items["X"] = _it("X", globs=["src/c.py"], state=RUNNING)
    live = {"X": Lease(holder="other", acquired_at=0, renewed_at=0, ttl_s=60, globs=["src/c.py"])}
    got = LP.independent_of(st, Config(), ["T", "U"], ["G", "C"], live=live, agent="me")
    assert got["rows"] == []
    assert {r["id"] for r in got["excluded"]} == {"G", "C"}
    assert "leased by other" in {r["id"]: r["why"] for r in got["excluded"]}["C"]


# -- (c) --lanes -----------------------------------------------------------------------------


def _clusters():
    """Two clusters joined only through the hot file `HUB.md`: A then A2 (needs A) and A3
    (writes A's files); B and B2 (B2 writes B's files)."""
    return _state(
        _it("A", globs=["src/a/**", "HUB.md"]),
        _it("A2", needs=["A"], globs=["src/a2.py"]),
        _it("A3", globs=["src/a/x.py"]),
        _it("B", globs=["src/b/**", "HUB.md"]),
        _it("B2", globs=["src/b/y.py", "HUB.md"]),
    )


def test_two_clusters_go_to_two_lanes_in_dependency_order_not_merged_by_the_hot_file():
    got = LP.plan_lanes(
        _clusters(), _hub_cfg("HUB.md"), ["A", "B", "A3", "B2"], lanes=2, per_lane=5, live={}
    )
    lanes = {ln["lane"]: _ids(ln["items"]) for ln in got["lanes"]}
    assert lanes == {"L1": ["A", "A3", "A2"], "L2": ["B", "B2"]}, got
    first = got["lanes"][0]
    assert first["first"] == "A"
    rows = {r["id"]: r for r in first["items"]}
    assert rows["A"]["ready"] is True and rows["A2"]["ready"] is False
    assert rows["A2"]["why"] == ["needs:A"]
    assert rows["A3"]["why"] == ["globs:src/a/**<>src/a/x.py"]
    assert got["excluded"] == [] and got["unplaced"] == [] and got["deferred"] == []


def test_without_the_hot_file_listed_everything_is_one_cluster():
    got = LP.plan_lanes(_clusters(), Config(), ["A", "B", "A3", "B2"], lanes=2, per_lane=5, live={})
    non_empty = [ln for ln in got["lanes"] if ln["items"]]
    assert len(non_empty) == 1, got


def test_a_cluster_longer_than_the_lane_is_cut_and_the_rest_deferred_not_spread():
    got = LP.plan_lanes(
        _clusters(), _hub_cfg("HUB.md"), ["A", "B", "A3", "B2"], lanes=2, per_lane=2, live={}
    )
    lanes = {ln["lane"]: _ids(ln["items"]) for ln in got["lanes"]}
    assert lanes == {"L1": ["A", "A3"], "L2": ["B", "B2"]}
    assert got["deferred"] == [{"id": "A2", "lane": "L1", "why": "same cluster as L1; after it"}]


def test_more_groups_than_room_leaves_the_lowest_ranked_unplaced():
    st = _state(*(_it(f"I{n}") for n in range(5)))
    got = LP.plan_lanes(st, Config(), [f"I{n}" for n in range(5)], lanes=2, per_lane=2, live={})
    assert [_ids(ln["items"]) for ln in got["lanes"]] == [["I0", "I2"], ["I1", "I3"]]
    assert got["unplaced"] == ["I4"]


def test_size_tags_balance_the_lanes():
    st = _state(_it("BIG", tags=["size:L"]), _it("S1", tags=["size:S"]), _it("S2", tags=["size:S"]))
    got = LP.plan_lanes(st, Config(), ["BIG", "S1", "S2"], lanes=2, per_lane=3, live={})
    assert [_ids(ln["items"]) for ln in got["lanes"]] == [["BIG"], ["S1", "S2"]]


def test_a_group_goes_whole_to_a_lane_with_room_rather_than_cut_in_the_lighter_one():
    """L1 holds a+b (load 2), L2 holds the heavy c (load 3) with more room: the cluster d+e
    goes whole to L2 instead of being cut in the lighter L1 (review finding, kimi-k3 #1)."""
    st = _state(
        _it("a", globs=["x/**"], tags=["size:S"]),
        _it("b", globs=["x/b.py"], tags=["size:S"]),
        _it("c", tags=["size:L"]),
        _it("d", globs=["y/**"]),
        _it("e", globs=["y/e.py"]),
    )
    got = LP.plan_lanes(st, Config(), ["a", "c", "d", "b", "e"], lanes=2, per_lane=3, live={})
    assert [_ids(ln["items"]) for ln in got["lanes"]] == [["a", "b"], ["c", "d", "e"]], got
    assert got["deferred"] == []


def test_the_size_weights_and_the_unsized_weight_are_the_projects_knobs():
    cfg = Config()
    cfg.next.size_weights = {"XL": 5, "S": 1}
    cfg.next.unsized_weight = 1
    st = _state(_it("BIG", tags=["size:xl"]), _it("U1"), _it("U2"), _it("U3"))
    got = LP.plan_lanes(st, cfg, ["BIG", "U1", "U2", "U3"], lanes=2, per_lane=4, live={})
    assert [_ids(ln["items"]) for ln in got["lanes"]] == [["BIG"], ["U1", "U2", "U3"]]
    assert [ln["load"] for ln in got["lanes"]] == [5, 3]


def test_per_lane_defaults_to_the_next_knob(repo):
    _queue(repo)
    run_cli(repo, "config", "next.per_lane", "1")
    got = _json(repo, "--lanes", "1")
    assert got["per_lane"] == 1 and len(got["lanes"][0]["items"]) == 1


# -- (d) live leases -------------------------------------------------------------------------


def test_an_item_overlapping_a_live_lease_is_excluded_and_named_with_its_followers():
    st = _clusters()
    st.items["X"] = _it("X", globs=["src/b/**"], state=RUNNING)
    live = {"X": Lease(holder="lane-9", acquired_at=0, renewed_at=0, ttl_s=60, globs=["src/b/**"])}
    got = LP.plan_lanes(
        st, _hub_cfg("HUB.md"), ["A", "B", "A3", "B2"], lanes=2, per_lane=5, live=live, agent="me"
    )
    placed = {i for ln in got["lanes"] for i in _ids(ln["items"])}
    assert placed == {"A", "A3", "A2"}
    ex = {r["id"]: r for r in got["excluded"]}
    assert set(ex) == {"B", "B2"}
    assert ex["B"]["why"].startswith("globs overlap X leased by lane-9")
    assert ex["B"]["waiting_on"] == ["X"]


def test_my_own_lease_does_not_exclude_my_next_item():
    st = _clusters()
    st.items["X"] = _it("X", globs=["src/b/**"], state=RUNNING)
    live = {"X": Lease(holder="me", acquired_at=0, renewed_at=0, ttl_s=60, globs=["src/b/**"])}
    got = LP.plan_lanes(st, _hub_cfg("HUB.md"), ["B"], lanes=1, per_lane=5, live=live, agent="me")
    assert _ids(got["lanes"][0]["items"]) == ["B"]
    assert got["excluded"] == []


# -- (e) determinism -------------------------------------------------------------------------


def test_the_same_state_gives_the_same_plan_whatever_the_insertion_order():
    items = list(_clusters().items.values())
    want = LP.plan_lanes(
        _state(*items), _hub_cfg("HUB.md"), ["A", "B", "A3", "B2"], lanes=2, per_lane=5, live={}
    )
    for seed in range(5):
        shuffled = items[:]
        random.Random(seed).shuffle(shuffled)
        got = LP.plan_lanes(
            _state(*shuffled),
            _hub_cfg("HUB.md"),
            ["A", "B", "A3", "B2"],
            lanes=2,
            per_lane=5,
            live={},
        )
        assert got == want


def test_the_lists_are_bounded_with_a_total():
    st = _state(*(_it(f"I{n:02d}") for n in range(30)))
    got = LP.plan_lanes(
        st, Config(), [f"I{n:02d}" for n in range(30)], lanes=2, per_lane=2, live={}, limit=5
    )
    assert len(got["unplaced"]) == 5 and got["unplaced_total"] == 26


@pytest.mark.parametrize(("lanes", "per_lane"), [(0, 1), (1, 0), (-1, 3)])
def test_lanes_and_per_lane_must_be_positive(lanes, per_lane):
    with pytest.raises(ValueError):
        LP.plan_lanes(_clusters(), Config(), [], lanes=lanes, per_lane=per_lane, live={})


# -- the surfaces: (f) zero events, (g) the JSON shape, CLI and MCP -------------------------


def _queue(repo: Path) -> None:
    run_cli(repo, "init")
    run_cli(repo, "phase", "add", "P", "--title", "p")
    add = ["task", "add"]
    run_cli(
        repo, *add, "A", "--title", "a", "--phase", "P", "--globs", "src/a/**", "--tags", "no-deps"
    )
    run_cli(
        repo, *add, "A2", "--title", "a2", "--phase", "P", "--globs", "src/a2.py", "--needs", "A"
    )
    run_cli(repo, *add, "A3", "--title", "a3", "--phase", "P", "--globs", "src/a/x.py")
    run_cli(repo, *add, "B", "--title", "b", "--phase", "P", "--globs", "src/b/**")
    run_cli(repo, *add, "C", "--title", "c", "--phase", "P", "--globs", "src/c.py")


def _events(repo: Path) -> int:
    return sum(
        len(p.read_text().splitlines()) for p in (repo / ".ddflow" / "events").glob("*.jsonl")
    )


def _json(repo, *argv):
    code, out, err = run_cli(repo, "--json", "next", *argv)
    assert code == 0, (code, out, err)
    return json.loads(out)


#: The pinned top-level shape of each mode's `--json` answer (g).
LANES_KEYS = {
    "mode",
    "lanes",
    "per_lane",
    "excluded",
    "excluded_total",
    "deferred",
    "deferred_total",
    "unplaced",
    "unplaced_total",
    "held_by_cap",
    "filter",
    "hint",
}
RELATED_KEYS = {"mode", "item", "rows", "rows_total", "held_by_cap", "filter", "hint"}
INDEPENDENT_KEYS = {
    "mode",
    "targets",
    "rows",
    "rows_total",
    "excluded",
    "excluded_total",
    "held_by_cap",
    "filter",
    "hint",
}
LANE_KEYS = {"lane", "first", "load", "items"}
LANE_ITEM_KEYS = {"id", "title", "ready", "group", "why"}


def test_lanes_over_the_cli_writes_no_event_and_keeps_its_shape(repo):
    _queue(repo)
    before = _events(repo)
    got = _json(repo, "--lanes", "2", "--per-lane", "4", "--phase", "P")
    assert _events(repo) == before  # (f)
    assert set(got) - {"schema"} == LANES_KEYS  # (g)
    assert got["mode"] == "lanes" and got["per_lane"] == 4
    for ln in got["lanes"]:
        assert set(ln) == LANE_KEYS
        for row in ln["items"]:
            assert set(row) == LANE_ITEM_KEYS
    placed = [_ids(ln["items"]) for ln in got["lanes"]]
    assert ["A", "A3", "A2"] in placed
    assert sorted(i for ids in placed for i in ids) == ["A", "A2", "A3", "B", "C"]


def test_related_and_independent_over_the_cli(repo):
    _queue(repo)
    before = _events(repo)
    rel = _json(repo, "--related", "A")
    assert set(rel) - {"schema"} == RELATED_KEYS
    assert _ids(rel["rows"]) == ["A3", "A2"]
    ind = _json(repo, "--independent-of", "A,B")
    assert set(ind) - {"schema"} == INDEPENDENT_KEYS
    assert _ids(ind["rows"]) == ["C"]
    assert _events(repo) == before


def test_the_text_view_names_the_first_claim_per_lane(repo):
    _queue(repo)
    code, out, err = run_cli(repo, "next", "--lanes", "2")
    assert code == 0, err
    assert "L1" in out and "ddflow claim A\n" in out, out
    got = _json(repo, "--lanes", "2")
    assert {ln["first"] for ln in got["lanes"]} == {"A", "B"}, got


def test_two_modes_at_once_are_refused(repo):
    _queue(repo)
    code, out, err = run_cli(repo, "next", "--lanes", "2", "--related", "A")
    assert code == 1, (out, err)


@pytest.mark.parametrize(
    "argv",
    [
        ("--per-lane", "3"),
        ("--lanes", "2", "--state", "ready"),
        ("--related", "A", "--lane", "x"),
        ("--lanes", "2", "--blocked"),
    ],
)
def test_a_flag_the_plan_cannot_honour_is_refused_not_dropped(repo, argv):
    _queue(repo)
    code, out, err = run_cli(repo, "next", *argv)
    assert code == 1, (argv, out, err)


def test_lanes_zero_is_refused_not_ignored(repo):
    _queue(repo)
    code, out, err = run_cli(repo, "next", "--lanes", "0")
    assert code == 1, (out, err)


def test_independent_of_ids_may_carry_spaces_after_commas(repo):
    _queue(repo)
    assert _ids(_json(repo, "--independent-of", "A, B")["rows"]) == ["C"]


def test_related_to_an_unknown_item_is_refused(repo):
    _queue(repo)
    code, out, err = run_cli(repo, "next", "--related", "NOPE")
    assert code == 1, (out, err)
    assert "NOPE" in out + err


def test_the_mcp_next_tool_takes_the_lanes_args(repo):
    from ddflow.surfaces.mcp import Server

    _queue(repo)
    reply = Server(repo, called_from=repo).handle(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "ddflow_next", "arguments": {"lanes": 2, "per_lane": 3}},
        }
    )
    text = reply["result"]["content"][0]["text"]
    assert "L1" in text and "lanes" in text, text
    props = {
        t["name"]: t
        for t in Server(repo, called_from=repo).handle(
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}
        )["result"]["tools"]
    }["ddflow_next"]["inputSchema"]["properties"]
    assert {"related", "independent_of", "lanes", "per_lane"} <= set(props)


def test_an_empty_list_from_an_mcp_caller_is_not_a_plan_request():
    from ddflow.surfaces.declared.lifecycle.next_lanes_text import asked

    assert not asked({"independent_of": [], "related": "", "lanes": None})
    assert asked({"lanes": 0}) and asked({"independent_of": ["A"]})


def test_size_labels_that_differ_only_in_case_are_refused():
    from ddflow.config_sections.next import _weights_problem

    assert "repeats" in _weights_problem({"S": 1, "s": 4})
    assert _weights_problem({"S": 1, "XL": 5}) == ""
