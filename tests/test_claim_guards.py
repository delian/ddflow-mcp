"""DX-claim-guards: a claim refusal is a registered guard in its own file."""

from __future__ import annotations

from typing import ClassVar

import pytest

from ddflow.core import outcome as O
from ddflow.core.registry import DuplicateName
from ddflow.services import claimguards as G


def _ctx(**kw):
    base = {
        "repo": None,
        "cfg": None,
        "events": [],
        "st": None,
        "item": "T1",
        "want": None,
        "me": "a",
    }
    return G.ClaimContext(**{**base, **kw})


@pytest.fixture
def clean():
    G.GUARDS.discover()
    saved = dict(G.GUARDS.table)
    yield
    G.GUARDS.table.clear()
    G.GUARDS.table.update(saved)


def test_the_builtin_guards_are_found_by_convention_in_run_order():
    assert [g.name for g in G.ordered()] == [
        "looping",
        "submodules",
        "queued",
        "reserved",
        "author",  # REV-unknown-author-fail-closed: a claim names its author model
        # the feature seams, registered now, passive until their task lands
        "limit",
        "quota",
        "freshness",
        "sync",
        "phasebranch",
        "lane_owner",  # RS-owner-epoch: a replaced owner may not claim as the lane
    ]


def test_a_new_guard_refuses_without_claim_py_being_edited(clean):
    seen = []

    @G.register("zz_quota", order=5)
    def quota(ctx):
        seen.append(ctx.item)
        return O.refused("item.claimed", "quota paused", id=ctx.item)

    out = G.run(_ctx())[0]
    assert out is not None and not out
    assert seen == ["T1"]
    assert G.ordered()[0].name == "zz_quota", "order=5 runs before the built-ins"


def test_every_guard_passing_lets_the_claim_through(clean):
    G.GUARDS.table.clear()
    G.register("zz_ok", lambda ctx: None)
    assert G.run(_ctx())[0] is None


def test_a_taken_name_is_an_error(clean):
    with pytest.raises(DuplicateName):
        G.register("looping")(lambda ctx: None)


def test_force_and_reclaim_are_the_usual_exemptions():
    assert _ctx(force=True).skip and _ctx(held_before=True).skip and not _ctx().skip


def test_a_note_is_collected_and_later_guards_still_run(clean):
    G.GUARDS.table.clear()
    G.register("zz_note", lambda ctx: G.Note("zz_note", "heads up"), order=15)
    refusal, notes = G.run(_ctx())
    assert refusal is None and [n.text for n in notes] == ["heads up"]
    G.register("zz_stop", lambda ctx: O.refused("item.claimed", "no", id=ctx.item), order=16)
    refusal, notes = G.run(_ctx())
    assert refusal is not None and [n.guard for n in notes] == ["zz_note"]
    assert G.Note("g", "t", {"k": 1}).as_dict() == {"guard": "g", "text": "t", "k": 1}


def test_order_is_keyword_only_so_a_number_is_not_taken_for_the_guard(clean):
    with pytest.raises(TypeError):
        G.register("zz_bad", 40)


def test_a_note_before_a_refusal_rides_on_the_refusal():
    import importlib

    C = importlib.import_module("ddflow.api.lifecycle.claim")

    refused = O.refused("item.claimed", "no", id="T1")
    out = C._refused_early(None, None, "T1", None, False, refused, [G.Note("g", "heads up")])
    assert out.data["claim_notes"] == [{"guard": "g", "text": "heads up"}]


def test_queued_guard_refusal_names_the_take_over_route(monkeypatch):
    """B577d271d24: the queued claim guard's refusal named neither `--force` nor an
    agent's `--approval request`, so `claim()`'s `_names_claim_override` returned the raw
    refusal instead of routing to `_claim_by_approval` -- the operator's take-over route --
    and `--approval request` filed nothing (exit 3, no pending approval). The queued guard
    must name the caller's route, exactly like the expired-lease refusal (Be62e44611e)."""
    import importlib

    from ddflow.services import waiting as WG

    Q = importlib.import_module("ddflow.api.lifecycle.claim_guard_queued")

    class It:
        globs: ClassVar = ["hot.py"]

    class St:
        items: ClassVar = {"T1": It()}

    class Waiter:
        item = "OTHER"

    ahead = Waiter()
    monkeypatch.setattr(WG, "queued_ahead", lambda st, cfg, item, holder, globs, now: [ahead])
    monkeypatch.setattr(
        WG, "queued_names", lambda mine, aheads, cfg: "queued behind OTHER (hot.py)"
    )
    out = Q._refuse_if_queued(_ctx(st=St()))
    assert out is not None and not out, out
    assert "--approval request" in out.reason, out.reason
