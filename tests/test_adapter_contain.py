"""The `Containment` port: the default adapter's behaviour, the fake's (CONFORMANCE) and `decide`.

The real adapter only reads the host (PATH, the runtime dir, /proc, /sys); nothing is started or
signalled here.
"""

from __future__ import annotations

import sys

import pytest

from ddflow.adapters import contain as C
from ddflow.adapters.contain import Containment, Facts, Lifetime, Tier, decide
from ddflow.adapters.fakes import FAKES
from ddflow.adapters.fakes.contain import FakeContainment


def containment_conformance(t: Containment) -> None:
    f = t.facts()
    assert isinstance(f, Facts)
    assert all(isinstance(getattr(f, k), bool) for k in f.__dataclass_fields__)
    assert isinstance(f.best(), Tier)


CONFORMANCE = {
    "Containment": {
        "real": lambda monkeypatch: C.SystemContainment(),
        "fake": lambda cls: cls(),
        "cases": containment_conformance,
    }
}


def test_the_adapter_and_the_fake_satisfy_the_port():
    assert isinstance(C.SystemContainment(), Containment)
    assert isinstance(FakeContainment(), Containment)
    assert FAKES["Containment"] is FakeContainment


@pytest.mark.skipif(sys.platform == "win32", reason="the process-group tier is POSIX")
def test_the_real_probe_reads_only_and_names_the_group_tier_on_posix():
    assert C.SystemContainment().facts().process_group is True


def test_the_best_tier_is_the_highest_the_host_offers():
    assert Facts(True, True, True, True).best() is Tier.SCOPE
    assert Facts(False, True, True, True).best() is Tier.CGROUP
    assert Facts(False, False, True, True).best() is Tier.SUBREAPER
    assert Facts(process_group=True).best() is Tier.GROUP
    assert Facts().best() is Tier.NONE


def test_an_ephemeral_process_takes_the_best_tier_and_is_torn_down():
    d = decide(Facts(True, True, True, True), Lifetime.EPHEMERAL)
    assert (d.tier, d.teardown, d.own_unit, d.refused) == (Tier.SCOPE, True, True, "")


def test_a_shared_daemon_gets_its_own_unit_when_a_cgroup_tier_exists_and_is_not_torn_down():
    d = decide(Facts(process_group=True, subreaper=True, cgroup_delegated=True), "shared-daemon")
    assert (d.tier, d.teardown, d.own_unit) == (Tier.CGROUP, False, True)
    low = decide(Facts(process_group=True), "shared-daemon")
    assert (low.tier, low.own_unit) == (Tier.GROUP, False)


def test_a_durable_process_is_left_alone_whatever_the_floor():
    d = decide(Facts(process_group=True), Lifetime.DURABLE, floor=3)
    assert (d.tier, d.teardown, d.refused) == (Tier.NONE, False, "")


def test_a_floor_the_host_cannot_meet_refuses_and_names_what_it_has():
    d = decide(Facts(subreaper=True, process_group=True), "ephemeral", floor=3)
    assert "needs tier 3" in d.refused and "subreaper" in d.refused
    assert decide(Facts(subreaper=True, process_group=True), "ephemeral", floor=1).refused == ""


def test_a_host_with_no_tier_is_accepted_at_floor_zero_and_refused_above():
    none = decide(Facts(), "ephemeral", floor=0)
    assert (none.tier, none.refused, none.teardown) == (Tier.NONE, "", False)
    assert decide(Facts(), "ephemeral", floor=1).refused


def test_a_floor_out_of_range_is_clamped_and_the_message_says_the_enforced_tier():
    d = decide(Facts(cgroup_delegated=True, process_group=True), "ephemeral", floor=10)
    assert "needs tier 3" in d.refused and "10" not in d.refused
    assert decide(Facts(process_group=True), "ephemeral", floor=-5).refused == ""


def test_an_unknown_lifetime_is_an_error_not_a_guess():
    with pytest.raises(ValueError):
        decide(Facts(process_group=True), "forever")


def test_a_session_bus_without_the_user_manager_socket_is_not_a_scope_tier(tmp_path, monkeypatch):
    import socket

    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    monkeypatch.setattr(C._fs, "which", lambda name: "/usr/bin/" + name)
    (tmp_path / "systemd").mkdir()
    # AF_UNIX paths are short: bind through a relative chdir
    monkeypatch.chdir(tmp_path)
    bus = socket.socket(socket.AF_UNIX)
    bus.bind("bus")
    try:
        assert C.SystemContainment._systemd_user() is False
        manager = socket.socket(socket.AF_UNIX)
        manager.bind("systemd/private")
        try:
            assert C.SystemContainment._systemd_user() is True
        finally:
            manager.close()
    finally:
        bus.close()
