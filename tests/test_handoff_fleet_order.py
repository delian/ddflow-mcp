"""B17de0f371d: `ddflow handoff` FLEET and RESUME put the live and just-died lanes first, apply the
ghost TTL the lanes view applies and count what they hide by class (it listed 1,763 agents
oldest-first, with the live lanes at the bottom)."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from lanes_fixture import T0, Log, build_inputs

from ddflow.services import handoff_pack as HP

NOW = T0 + 100_000


def _lane(
    g: Log,
    name: str,
    item: str,
    claim_t: float,
    beat_t: float = 0.0,
    done_t: float = 0.0,
    ttl: int = 1800,
):
    g.task(item, f"{item}.py")
    g.session(name, f"s-{name}", claim_t - 5, tool="claude-code", model="m")
    g.add(
        "lease.acquired", item, name, claim_t, holder=name, at=claim_t, ttl_s=ttl, kind="task",
        globs=[f"{item}.py"], worktree=f"/wt/{name}", branch=f"ddflow/{item}",
    )  # fmt: skip
    g.add("item.started", item, name, claim_t)
    if beat_t:
        g.beat(name, item, beat_t)
    if done_t:
        g.complete(name, item, done_t)


def _fleet() -> Log:
    g = Log()
    _lane(g, "live", "L1", NOW - 600, NOW - 60)
    _lane(g, "dwl", "L2", NOW - 2400, NOW - 2300, ttl=5400)  # quiet for 38 min, lease still live
    _lane(g, "recent", "L3", NOW - 4000, NOW - 3500)  # lease lapsed, inside the ghost TTL
    for i in range(4):  # ancient lanes that stopped with unfinished items
        _lane(g, f"ghost{i}", f"G{i}", T0 + i * 100, T0 + i * 100 + 50)
    for i in range(3):  # ancient finished lanes
        _lane(g, f"done{i}", f"D{i}", T0 + 500 + i, T0 + 600 + i, T0 + 700 + i)
    return g


def _pack(g: Log, edit=None):
    st, cfg, plan = build_inputs(g.events, NOW)
    if edit:
        edit(cfg)
    return HP.build(g.events, st, cfg, NOW, plan), cfg


def _names(pack: dict) -> list[str]:
    return [e["name"] for e in pack["fleet"]]


def test_the_live_lanes_come_first_not_last_and_the_dead_with_a_live_lease_lead():
    pack, _ = _pack(_fleet())
    names = _names(pack)
    assert names[:3] == ["dwl", "live", "recent"], names  # dead-with-live-lease, live, just died


def test_ghosts_are_left_out_and_counted_by_class():
    pack, _ = _pack(_fleet())
    names = _names(pack)
    assert not any(n.startswith(("ghost", "done")) for n in names)
    assert (
        pack["fleet_hidden"] == {"stalled": 4, "idle": 3} or sum(pack["fleet_hidden"].values()) == 7
    )
    assert pack["fleet_total"] == 10  # everything on record, as before
    text = HP.render(pack, NOW)
    assert "7 ghost agent(s) hidden" in text and "lanes.ghost_after_s" in text


def test_a_ghost_ttl_of_zero_hides_nothing():
    def edit(cfg):
        cfg.lanes.ghost_after_s = 0
        cfg.handoff_pack.max_rows = 0

    pack, _ = _pack(_fleet(), edit)
    assert len(pack["fleet"]) == 10 and pack["fleet_hidden"] == {}


def test_within_a_group_the_newest_lane_comes_first():
    g = Log()
    _lane(g, "older", "A", NOW - 5000, NOW - 4900)
    _lane(g, "newer", "B", NOW - 3000, NOW - 2900)
    pack, _ = _pack(g)
    assert _names(pack) == ["newer", "older"]


def test_resume_lists_the_dead_with_a_live_lease_first_then_the_newest_dead():
    pack, _ = _pack(_fleet())
    lanes = [r["lane"] for r in pack["resume"]]
    assert lanes[:2] == ["dwl", "recent"], lanes
    dwl = pack["resume"][0]
    assert dwl["lease_live"] is True and dwl["lease_s"] > 0 and dwl["item"] == "L2"
    assert dwl["command"].startswith("DDFLOW_AGENT=dwl ddflow lanes brief dwl")
    assert pack["resume"][1]["lease_live"] is False


def test_resume_hides_ghost_resumes_and_counts_them():
    pack, _ = _pack(_fleet())
    assert not any(r["lane"].startswith("ghost") for r in pack["resume"])
    assert pack["resume_hidden"] == {"stalled": 4}
    assert "4 older stopped lane(s)" in HP.render(pack, NOW)


def test_the_live_lane_is_not_offered_for_resume():
    pack, _ = _pack(_fleet())
    assert "live" not in [r["lane"] for r in pack["resume"]]


def test_a_thousand_ghosts_do_not_bury_the_live_lanes_or_the_cap():
    g = Log()
    _lane(g, "live", "L1", NOW - 600, NOW - 60)
    for i in range(300):
        _lane(g, f"old{i}", f"O{i}", T0 + i, T0 + i + 10)
    pack, _ = _pack(g)
    assert _names(pack) == ["live"] and sum(pack["fleet_hidden"].values()) == 300
    assert pack["fleet_total"] == 301
    assert pack["resume"] == [] and sum(pack["resume_hidden"].values()) == 300


def test_the_pack_stays_deterministic():
    a, _ = _pack(_fleet())
    b, _ = _pack(_fleet())
    assert a["fleet"] == b["fleet"] and a["resume"] == b["resume"]


def test_the_wire_form_carries_only_class_counts_for_what_it_hides():
    pack, _ = _pack(_fleet())
    assert all(isinstance(k, str) and isinstance(v, int) for k, v in pack["fleet_hidden"].items())
    assert all(isinstance(k, str) and isinstance(v, int) for k, v in pack["resume_hidden"].items())
