"""HYB-coresident-user-agent (1): endpoint slots count consumers ddflow did not start."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from ddflow.config import Config, InvalidValue
from ddflow.services import slots as S
from ddflow.services.lanes import capacity as C
from ddflow.services.lanes.endpoint import Endpoint


def ep() -> Endpoint:
    return Endpoint("lan-kimi", "http://HOST:8000/v1", "m", concurrency=None)


def test_external_consumer_fills_the_only_slot_and_refusal_says_waiting_cannot_help() -> None:
    pools = C.pools_for(ep(), 1, {}, external={"lan-kimi": 1})
    msg = C.refusals(C.view(pools, {}))[0]
    assert "1 of 1 slots are declared as consumers ddflow did not start" in msg
    assert "[lanes.external_consumers]" in msg and "route name" in msg
    assert "lower that declaration or raise [lanes] endpoint_slots" in msg
    assert "wait" not in msg  # a static declaration does not end


def test_external_plus_busy_lane_refusal_names_both_holders() -> None:
    pools = C.pools_for(Endpoint("r", "http://H/v1", "m", concurrency=2), 1, {}, external={"r": 1})
    msg = C.refusals(C.view(pools, {"ep-r": 1}))[0]
    assert "2 of 2 slots busy" in msg
    assert "1 held by ddflow lanes on this host" in msg
    assert "1 by consumers ddflow did not start" in msg
    assert "wait for one to end" in msg and "endpoint_slots" in msg


def test_ddflow_lane_holder_is_named_too() -> None:
    heads = C.view(C.pools_for(ep(), 1, {}), {"ep-lan-kimi": 1})
    msg = C.refusals(heads)[0]
    assert "1 held by ddflow lanes" in msg and "did not start" not in msg


def test_external_shrinks_what_a_lane_may_acquire(tmp_path: Path) -> None:
    pools = C.pools_for(Endpoint("r", "http://H/v1", "m", concurrency=2), 1, {}, external={"r": 1})
    with C.acquire(pools, 0, tmp_path) as held:  # one slot left for ddflow
        assert len(held.slots["ep-r"]) == 1
        with pytest.raises(S.SlotsTimeout):
            with C.acquire(pools, 0, tmp_path):
                pass


def test_external_covering_everything_refuses_acquire(tmp_path: Path) -> None:
    pools = C.pools_for(ep(), 1, {}, external={"lan-kimi": 1})
    with pytest.raises(S.SlotsTimeout):
        with C.acquire(pools, 0, tmp_path):
            pass


def test_no_declaration_is_unchanged(tmp_path: Path) -> None:
    pools = C.pools_for(ep(), 1, {})
    assert pools[0].external == 0 and pools[0].usable == 1
    with C.acquire(pools, 0, tmp_path):
        pass


def test_config_knob_validates() -> None:
    assert Config().lanes.external_consumers == {}
    Config.check({"lanes": {"external_consumers": {"lan-kimi": 1}}}, layer="local")
    for bad in ({"r": -1}, {"r": "1"}, {"r": True}, [1]):
        with pytest.raises(InvalidValue):
            Config.check({"lanes": {"external_consumers": bad}}, layer="local")


def test_resource_pool_refusal_does_not_advise_endpoint_slots() -> None:
    heads = C.view((C.Pool("gpu", 1),), {"gpu": 1})
    msg = C.refusals(heads)[0]
    assert "endpoint_slots" not in msg and "[schedule] resources" in msg


def test_holders_keep_real_lanes_when_the_declaration_fills_the_pool() -> None:
    # a declaration enabled while a lane runs: busy clamps to the limit, the lane stays named
    heads = C.view(C.pools_for(ep(), 1, {}, external={"lan-kimi": 1}), {"ep-lan-kimi": 1})
    assert heads[0].flocked == 1
    assert "1 held by ddflow lanes" in C._holders(heads[0])


def test_structural_refusal_still_names_a_running_lane() -> None:
    heads = C.view(C.pools_for(ep(), 1, {}, external={"lan-kimi": 1}), {"ep-lan-kimi": 1})
    msg = C.refusals(heads)[0]
    assert "lower that declaration" in msg and "held by ddflow lanes on this host: 1" in msg


def test_spawn_remedy_follows_the_reason() -> None:
    from ddflow.services.spawn import run as SR

    for ext, busy, want_wait in ((1, 0, False), (0, 1, True)):
        pools = C.pools_for(ep(), 1, {}, external={"lan-kimi": ext})
        why = C.refusals(C.view(pools, {"ep-lan-kimi": busy}))
        out = SR._route(SimpleNamespace(key_missing="", endpoint_refusals=tuple(why)))  # type: ignore[arg-type]
        assert len(out) == 1
        assert ("wait for the holder" in out[0].next) is want_wait, out[0]


def test_spawn_remedies_name_the_route_concurrency_too() -> None:
    from ddflow.services.spawn import run as SR

    for why in (
        C.refusals(C.view(C.pools_for(ep(), 1, {}, external={"lan-kimi": 1}), {})),
        C.refusals(C.view(C.pools_for(ep(), 1, {}), {"ep-lan-kimi": 1})),
    ):
        out = SR._route(SimpleNamespace(key_missing="", endpoint_refusals=tuple(why)))  # type: ignore[arg-type]
        assert "concurrency" in out[0].next


def test_resource_pool_named_ep_still_gets_the_resource_hint() -> None:
    pools = C.pools_for(ep(), 1, {"ep-gpu": 1}, ["ep-gpu:1"])
    gpu = next(p for p in pools if p.name == "ep-gpu")
    assert not gpu.endpoint
    msg = C.refusals(C.view((gpu,), {"ep-gpu": 1}))[0]
    assert "endpoint_slots" not in msg and "[schedule] resources" in msg


def test_busy_figure_matches_the_holders_it_lists() -> None:
    pools = C.pools_for(ep(), 1, {})
    msg = C.refusals(C.view(pools, {"ep-lan-kimi": 3}))[0]
    assert "3 of 1 slots busy" in msg and "3 held by ddflow lanes" in msg
