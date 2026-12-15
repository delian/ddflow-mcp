"""DX-claim-guards-consumers: the five claim-time behaviours the feature tasks add are
seams in their own `claim_guard_*.py` modules, ordered now so none edits `claim.py`.

Each seam is a registered guard that returns `None` today: the feature that owns it
(B-af-claim-limit, B-quota-pause, RR-freshness, DX-sync-points, BR-phase-branch) fills in
the refusal or note from inside its own module. This pins the names and the order slots so
the ownership stays one-task-one-file once those features land.
"""

from __future__ import annotations

from ddflow.services import claimguards as G

CONSUMER_ORDERS = {
    # name -> (order, owning task)
    "limit": (40, "B-af-claim-limit"),
    "quota": (50, "B-quota-pause"),
    "freshness": (60, "RR-freshness"),
    "sync": (70, "DX-sync-points"),
    "phasebranch": (80, "BR-phase-branch"),
}


def _ctx():
    return G.ClaimContext(repo=None, cfg=None, events=[], st=None, item="T1", want=None, me="a")


def test_every_consumer_seam_is_registered_by_convention():
    guards = {g.name: g for g in G.ordered()}
    assert set(guards) == {
        "looping",
        "queued",
        "reserved",
        "submodules",
        "lane_owner",
        "author",
        *CONSUMER_ORDERS,
    }


def test_consumer_seams_hold_their_reserved_order_slots_after_the_builtins():
    orders = {g.name: g.order for g in G.ordered()}
    for name, (order, _task) in CONSUMER_ORDERS.items():
        assert orders[name] == order, name


def test_each_consumer_seam_is_passive_until_its_feature_lands():
    for name, (_order, _task) in CONSUMER_ORDERS.items():
        assert G.GUARDS[name].check(_ctx()) is None, name
