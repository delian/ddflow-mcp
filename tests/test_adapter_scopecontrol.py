"""The `ScopeControl` port: the default adapter's guard and the fake's (CONFORMANCE).

Nothing here talks to a real user manager: the adapter is pointed at a stub `systemctl`.
"""

from __future__ import annotations

import stat

from ddflow.adapters import scopecontrol as SC
from ddflow.adapters.fakes import FAKES
from ddflow.adapters.fakes.scopecontrol import FakeScopeControl
from ddflow.adapters.scopecontrol import ScopeControl

UNIT = "ddflow-ci-x-1-abc123"


def scope_control_conformance(t: ScopeControl) -> None:
    assert t.stop("not-a-ddflow-unit") is False, "only a ddflow-owned unit name is ever stopped"
    assert t.stop("") is False
    assert t.stop("ddflow-ci-../etc") is False
    assert t.stop("ddflow-ci-a b") is False
    assert isinstance(t.stop(UNIT + "-never-started"), bool)


def _stub(tmp_path, monkeypatch, code=0):
    log = tmp_path / "calls.txt"
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    exe = bin_ / "systemctl"
    exe.write_text(f'#!/bin/sh\necho "$@" >> {log}\nexit {code}\n')
    exe.chmod(exe.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", f"{bin_}:/usr/bin:/bin")
    return log


CONFORMANCE = {
    "ScopeControl": {
        "real": lambda monkeypatch: SC.SystemScopeControl(),
        "fake": lambda cls: cls(),
        "cases": scope_control_conformance,
    }
}


def test_the_adapter_and_the_fake_satisfy_the_port():
    assert isinstance(SC.SystemScopeControl(), ScopeControl)
    assert isinstance(FakeScopeControl(), ScopeControl)
    assert FAKES["ScopeControl"] is FakeScopeControl


def test_the_real_adapter_stops_exactly_the_named_scope(tmp_path, monkeypatch):
    log = _stub(tmp_path, monkeypatch)
    assert SC.SystemScopeControl().stop(UNIT) is True
    assert log.read_text().split() == ["--user", "stop", f"{UNIT}.scope"]


def test_a_stop_the_manager_refuses_is_false_not_an_error(tmp_path, monkeypatch):
    _stub(tmp_path, monkeypatch, code=5)
    assert SC.SystemScopeControl().stop(UNIT) is False


def test_a_foreign_unit_never_reaches_systemctl(tmp_path, monkeypatch):
    log = _stub(tmp_path, monkeypatch)
    for name in ("sshd", "user.slice", "ddflow-ci-x;rm", "app-ddflow-ci-x"):
        assert SC.SystemScopeControl().stop(name) is False
    assert not log.exists()


def test_the_fake_records_stops_and_refuses_the_same_names():
    t = FakeScopeControl()
    assert t.stop(UNIT) is True and t.stopped == [UNIT]
    assert t.stop("sshd") is False and t.stopped == [UNIT]
