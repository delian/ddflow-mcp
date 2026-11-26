"""The `next --lanes` text numbers a lane's items by position (B0de4b26055).

Each row printed its linked group's index as the list number, so a lane holding one four-item
cluster read `1. 1. 1. 1.` and a lane's third group of two read `3. 3.`. Rows are now numbered
1..n in claim order, with the group shown apart (`[g1]`); the JSON `group` field is unchanged.
"""

from __future__ import annotations

from types import SimpleNamespace

from ddflow.surfaces.declared.lifecycle.next_lanes_text import text


def _row(iid: str, group: int, ready: bool = True, why=()):
    return {"id": iid, "title": f"t {iid}", "ready": ready, "group": group, "why": list(why)}


def _out(items):
    lane = {"lane": "L1", "first": items[0]["id"], "load": 4, "items": items}
    data = {
        "mode": "lanes", "lanes": [lane], "per_lane": 6, "excluded": [], "excluded_total": 0,
        "deferred": [], "deferred_total": 0, "unplaced": [], "unplaced_total": 0, "hint": "",
    }  # fmt: skip
    return SimpleNamespace(data=data, reason="")


def test_one_cluster_is_numbered_one_to_n_with_its_group_shown():
    out = text(_out([_row("A", 1), _row("B", 1, why=["needs:A"]), _row("C", 1), _row("D", 1)]))
    rows = [ln.strip() for ln in out.splitlines() if ln.startswith("    ")]
    assert [r.split(".", 1)[0] for r in rows] == ["1", "2", "3", "4"], out
    assert all("[g1]" in r for r in rows), out


def test_a_later_group_keeps_counting_and_names_its_group():
    out = text(_out([_row("A", 1), _row("B", 2), _row("C", 3), _row("D", 3)]))
    rows = [ln.strip() for ln in out.splitlines() if ln.startswith("    ")]
    assert [r.split(" ", 2)[:2] for r in rows] == [
        ["1.", "[g1]"], ["2.", "[g2]"], ["3.", "[g3]"], ["4.", "[g3]"],
    ], out  # fmt: skip
