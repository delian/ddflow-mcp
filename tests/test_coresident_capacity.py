"""HYB-coresident-user-agent (1): endpoint slots count consumers ddflow did not start."""

from __future__ import annotations

from pathlib import Path

import pytest

from ddflow.config import Config
from ddflow.services import slots as S
from ddflow.services.lanes import capacity as C
from ddflow.services.lanes.endpoint import Endpoint


def ep() -> Endpoint:
    return Endpoint("lan-kimi", "http://HOST:8000/v1", "m", concurrency=None)


def test_external_consumer_fills_the_only_slot_and_refusal_names_holder() -> None:
    pools = C.pools_for(ep(), 1, {}, external={"lan-kimi": 1})
    heads = C.view(pools, {})
    msg = C.refusals(heads)[0]
    assert "1 of 1 slots busy" in msg
    assert "consumers ddflow did not start" in msg
    assert "[lanes.external_consumers]" in msg
    assert "wait" in msg and "endpoint_slots" in msg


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
    cfg = Config()
    assert cfg.lanes.external_consumers == {}


def test_resource_pool_refusal_does_not_advise_endpoint_slots() -> None:
    heads = C.view((C.Pool("gpu", 1),), {"gpu": 1})
    msg = C.refusals(heads)[0]
    assert "endpoint_slots" not in msg and "[schedule] resources" in msg
