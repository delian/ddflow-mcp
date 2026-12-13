"""A lane's private HOME must not move ddflow's host-wide state (B-lane-home-host-wide-locks):
the suite lock, the endpoint and GPU slots, the usage samples and the self-upgrade record are
shared by everything the operator runs on this host. Every home here is a fake one under tmp."""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import pytest

from ddflow.services import lane_driver as ld
from ddflow.services import lane_headless as lh
from ddflow.services import meters_base, selfupgrade, suitelock
from ddflow.services.approvals import harness as H
from ddflow.services.lanes import capacity

ROOT = Path(__file__).resolve().parents[1]
HOST_VAR = "DDFLOW_HOST_STATE_HOME"

#: What a process inside a lane resolves, written to argv[1] as JSON.
PROBE = """
import json, os, sys
from ddflow.services import meters_base, selfupgrade, suitelock
from ddflow.services.lanes import capacity
pool = capacity.Pool("ep-probe", 1)
try:
    with capacity.acquire((pool,), 0):
        slot = "taken"
except Exception as e:
    slot = type(e).__name__
out = {
    "suites": str(suitelock.state_dir()),
    "slots": str(capacity.slot_dir()),
    "samples": str(meters_base.state_dir()),
    "upgrade": str(selfupgrade._state().root),
    "slot": slot,
    "home": os.environ["HOME"],
}
open(sys.argv[1], "w").write(json.dumps(out))
"""


@pytest.fixture
def operator(monkeypatch, tmp_path):
    """The operator's own shell: a fake HOME, no XDG_STATE_HOME, not itself a lane."""
    home = tmp_path / "operator-home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    for name in ("XDG_STATE_HOME", H.OPERATOR_HOME_ENV, HOST_VAR):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("PYTHONPATH", str(ROOT))
    return home


def _dirs() -> dict[str, str]:
    return {
        "suites": str(suitelock.state_dir()),
        "slots": str(capacity.slot_dir()),
        "samples": str(meters_base.state_dir()),
        "upgrade": str(selfupgrade._state().root),
    }


def _lane(tmp_path: Path) -> dict[str, str]:
    """Launch a real lane (private HOME) and return what it resolved."""
    out = tmp_path / "lane.json"
    script = tmp_path / "probe.py"  # a file: braces in an argv element read as placeholders
    script.write_text(PROBE)
    spec = ld.LaunchSpec(
        name="t",
        argv=(sys.executable, str(script), str(out)),
        cwd=tmp_path,
        home=tmp_path / "lane-home",
        pass_env=("PATH", "PYTHONPATH"),
    )
    driver = lh.ProcessHeadless()
    run = driver.start(spec)
    assert not isinstance(run, ld.Result), run
    for _ in range(600):
        if out.exists() and out.read_text():
            break
        time.sleep(0.1)
    got = json.loads(out.read_text())
    assert got.pop("home") != str(tmp_path / "operator-home")  # the lane HOME stays private
    return got


@pytest.mark.parametrize("custom", [False, True], ids=["default-state", "operator-XDG_STATE_HOME"])
def test_a_lane_shares_the_hosts_state_dirs_and_slots(monkeypatch, tmp_path, operator, custom):
    if custom:  # the lane does not inherit the variable: the launcher must hand it over
        monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "operator-state"))
    host = _dirs()
    base = tmp_path / "operator-state" if custom else operator / ".local" / "state"
    assert host["suites"] == str(base / "ddflow" / "suites")
    with capacity.acquire((capacity.Pool("ep-probe", 1),), 0):
        got = _lane(tmp_path)
    assert got.pop("slot") == "SlotsTimeout"  # the host's slot is seen as held
    assert got == host


def test_a_lane_told_only_the_operator_home_still_uses_the_hosts_state(monkeypatch, tmp_path):
    op, lane = tmp_path / "op", tmp_path / "lane"
    monkeypatch.setenv("HOME", str(lane))
    monkeypatch.setenv(H.OPERATOR_HOME_ENV, str(op))
    monkeypatch.delenv("XDG_STATE_HOME", raising=False)
    monkeypatch.delenv(HOST_VAR, raising=False)
    state = op / ".local" / "state" / "ddflow"
    assert _dirs() == {
        "suites": str(state / "suites"),
        "slots": str(state / "lane-slots"),
        "samples": str(state),
        "upgrade": str(state),
    }


def test_an_explicit_xdg_state_home_still_wins(monkeypatch, tmp_path):
    monkeypatch.setenv(H.OPERATOR_HOME_ENV, str(tmp_path / "op"))
    monkeypatch.setenv(HOST_VAR, str(tmp_path / "host"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "mine"))
    assert suitelock.state_dir() == tmp_path / "mine" / "ddflow" / "suites"
    assert capacity.slot_dir() == tmp_path / "mine" / "ddflow" / "lane-slots"


def test_a_lane_launched_by_a_lane_gets_the_same_state_home(monkeypatch, tmp_path, operator):
    monkeypatch.setenv("HOME", str(tmp_path / "outer-lane-home"))
    monkeypatch.setenv(H.OPERATOR_HOME_ENV, str(operator))
    monkeypatch.setenv(HOST_VAR, str(tmp_path / "host-state"))
    got = _lane(tmp_path)
    assert got.pop("slot") == "taken"
    assert got == _dirs()
    assert got["suites"] == str(tmp_path / "host-state" / "ddflow" / "suites")


def test_no_home_at_all_is_an_error_and_the_launch_is_refused(monkeypatch, tmp_path):
    from ddflow.adapters import platform as PLATFORM

    class NoHome:
        def home_dir(self):
            raise RuntimeError("Could not determine home directory.")

    for name in ("HOME", "XDG_STATE_HOME", H.OPERATOR_HOME_ENV, HOST_VAR):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(PLATFORM, "DEFAULT", NoHome())
    with pytest.raises(RuntimeError, match="XDG_STATE_HOME"):
        suitelock.state_dir()
    spec = ld.LaunchSpec(name="t", argv=(sys.executable,), home=tmp_path / "lane-home")
    out = lh._prepare(spec, [])  # a lane would lock under its private HOME: two, two locks
    assert isinstance(out, ld.Result) and "XDG_STATE_HOME" in out.detail


@pytest.mark.parametrize("bad", ["state", "~/state", "$HOME/.local/state"])
def test_a_relative_state_variable_is_ignored_not_a_lock_per_directory(
    monkeypatch, tmp_path, operator, bad
):
    default = operator / ".local" / "state" / "ddflow" / "suites"
    monkeypatch.setenv(HOST_VAR, bad)
    assert suitelock.state_dir() == default
    monkeypatch.setenv(HOST_VAR, str(tmp_path / "host"))
    monkeypatch.setenv("XDG_STATE_HOME", bad)  # invalid by the XDG specification
    assert suitelock.state_dir() == tmp_path / "host" / "ddflow" / "suites"


def test_a_relative_home_is_an_error_not_a_lock_per_directory(monkeypatch):
    monkeypatch.setenv(H.OPERATOR_HOME_ENV, "relative-home")
    for name in ("XDG_STATE_HOME", HOST_VAR):
        monkeypatch.delenv(name, raising=False)
    with pytest.raises(RuntimeError, match="XDG_STATE_HOME"):
        suitelock.state_dir()
