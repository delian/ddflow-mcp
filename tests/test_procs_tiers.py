"""`ddflow procs --tiers`: what the host offers and what each lifetime gets (PC-containment-port)."""

from __future__ import annotations

from ddflow.adapters.contain import Facts
from ddflow.adapters.fakes.contain import FakeContainment
from ddflow.api import procs as P


def _run(repo, host, **kw):
    return P.procs(repo, host=host, **kw)


def test_it_names_the_best_tier_and_each_lifetimes_outcome(tmp_path, monkeypatch):
    monkeypatch.delenv("DDFLOW_PROCS_CONTAINMENT_FLOOR", raising=False)
    out = _run(tmp_path, FakeContainment(Facts(True, True, True, True)))
    t = out.data["tiers"]
    assert t["best"] == 3 and t["floor"] == 0
    assert t["lifetimes"]["ephemeral"]["teardown"] is True
    assert t["lifetimes"]["durable"]["tier"] == -1


def test_a_host_below_the_floor_shows_the_refusal(tmp_path, monkeypatch):
    monkeypatch.setenv("DDFLOW_PROCS_CONTAINMENT_FLOOR", "3")
    out = _run(tmp_path, FakeContainment(Facts(process_group=True)))
    assert "needs tier 3" in out.data["tiers"]["lifetimes"]["ephemeral"]["refused"]
    assert "REFUSED" in out.data["text"]
