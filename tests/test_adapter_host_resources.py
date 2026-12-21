"""The host-resources port, its Linux adapter and its fake (RES-probe-port): one contract."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from ddflow.adapters.fakes.host_resources import FakeHostResources
from ddflow.adapters.host_resources import FIELDS, HostResources, Resources


def _cases(probe) -> None:
    """A reading is a `Resources` whose every figure is a float or None (never a bare 0 for
    unknown) and whose payload names every field."""
    assert isinstance(probe, HostResources)
    got = probe.read()
    assert isinstance(got, Resources)
    for name in FIELDS:
        assert getattr(got, name) is None or isinstance(getattr(got, name), float)
    assert set(FIELDS) <= set(got.to_dict())


def _real(monkeypatch):
    from ddflow.infra.hostprobe import HostProbe

    return HostProbe(paths={})


def _fake(monkeypatch):
    return FakeHostResources(Resources(cpu_pct=1.0))


CONFORMANCE = {"HostResources": {"real": _real, "fake": _fake, "cases": _cases}}


def test_the_fake_with_no_script_is_all_unknown():
    assert all(getattr(FakeHostResources().read(), f) is None for f in FIELDS)
