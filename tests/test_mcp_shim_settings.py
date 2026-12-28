"""B3c1a12e3fd: a changed `[mcp]` setting of the shim reaches the next connection.

A shim cannot read ddflow's config: it takes its settings from the interface snapshot, which is
written now and then. Real shims and workers here, with a scripted client; what a shim goes by is
read from the record it keeps (`mcpshim.stale`)."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from _cli_helpers import run_cli
from _templates import installed_project
from test_mcp_soft_e2e import LISTS_AGAIN, install, shim_changed  # noqa: F401 -- a fixture

from ddflow.api import mcp_snapshot as MS
from ddflow.mcpshim import limits as L
from ddflow.mcpshim import proto as WP
from ddflow.mcpshim import restart as RS
from ddflow.mcpshim import shim as SH
from ddflow.mcpshim import snapshot as S
from ddflow.mcpshim import stale as ST

GOVERNS = ("ddflow/api/mcp_snapshot.py", "ddflow/mcpshim/restart.py")
ROOT = Path(__file__).resolve().parents[1]
KEY = "mcp.shim_hard_restart"


@pytest.fixture
def proj(repo, monkeypatch):
    for k in [k for k in os.environ if k.startswith("DDFLOW_")]:
        monkeypatch.delenv(k)
    installed_project(repo)
    work(repo)  # a first connection: its worker writes the snapshot
    return repo


def work(repo, seen: dict | None = None) -> dict:
    """One connection that makes a call; what its shim says it goes by, before it ends."""
    proc = subprocess.Popen(
        [sys.executable, "-P", "-m", "ddflow.mcpshim.shim", "--repo", str(repo)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
        cwd=repo, env={**os.environ, "PYTHONPATH": str(ROOT)},
    )  # fmt: skip

    def ask(rid, method, **params):
        msg = {"jsonrpc": "2.0", "id": rid, "method": method, "params": params}
        proc.stdin.write(json.dumps(msg) + "\n")
        proc.stdin.flush()
        while (got := json.loads(proc.stdout.readline())).get("id") != rid:
            pass
        if seen is not None:
            seen[rid] = got["result"]

    try:
        client = {"name": "kilo", "version": "9"}
        ask(1, "initialize", protocolVersion="2025-11-25", capabilities={}, clientInfo=client)
        ask(2, "tools/call", name="ddflow_help", arguments={})
        ask(3, "tools/call", name="ddflow_help", arguments={})
        return json.loads((repo / ST.REGISTRY / f"{proc.pid}.json").read_text())
    finally:
        proc.stdin.close()
        proc.wait(60)


def cached(repo) -> int:
    return S.read(repo)["limits"]["hard_restart"]


def by_hand(repo, mode):
    (repo / ".ddflow" / "local" / "config.toml").write_text(
        f'[mcp]\nshim_hard_restart = "{mode}"\n'
    )


def test_the_next_connection_goes_by_a_setting_changed_with_ddflow_config(proj):
    assert work(proj)["restart"] == L.RESTART_OFF
    code, out, err = run_cli(proj, "config", KEY, "auto", "--local")
    assert code == 0, out + err
    assert cached(proj) == L.RESTART_AUTO, "before any connection"
    assert work(proj)["restart"] == L.RESTART_AUTO
    run_cli(proj, "config", KEY, "off", "--local")
    assert work(proj)["restart"] == L.RESTART_OFF


def test_a_setting_turned_off_by_hand_counts_from_the_first_worker(proj):
    """The connection began on the old value: its worker reads the config and tells it."""
    run_cli(proj, "config", KEY, "auto", "--local")
    by_hand(proj, "off")
    assert cached(proj) == L.RESTART_AUTO
    assert work(proj)["restart"] == L.RESTART_OFF
    assert cached(proj) == L.RESTART_OFF, "and the next connection starts right"


def test_a_setting_turned_on_by_hand_reaches_the_next_but_one(proj):
    by_hand(proj, "auto")
    work(proj)
    assert cached(proj) == L.RESTART_AUTO


def a_shim(tmp_path, **limits):
    return SH.Shim(tmp_path, ["-"], env={}, limits=limits)


def greet(shim, limits):
    worker = type("W", (), {"ready": type("E", (), {"set": lambda self: None})()})()
    frame = WP.worker_hello(digest="d", version="1", limits=limits)
    RS.said_hello(shim, worker, WP.decode(WP.encode(frame)))


def test_what_a_worker_says_replaces_all_and_is_clamped(tmp_path):
    shim = a_shim(tmp_path, restart_max=9, stale_swap=0)
    greet(shim, {"hard_restart": 1, "restart_max": 10**9, "nonsense": 4, "announce": "x"})
    assert shim.lim["hard_restart"] == 1 and shim.lim["restart_max"] == L.CEILINGS["restart_max"]
    assert shim.lim["stale_swap"] == L.DEFAULTS["stale_swap"] and "nonsense" not in shim.lim


@pytest.mark.parametrize("said", [None, {}, "text", 7])
def test_a_worker_that_says_nothing_usable_changes_nothing(tmp_path, said):
    """An older ddflow's worker, or a config that cannot be read."""
    shim = a_shim(tmp_path, restart_max=9)
    greet(shim, said)
    assert shim.lim["restart_max"] == 9


def test_announcing_follows_the_setting_of_now(tmp_path):
    from ddflow.mcpshim import announce as A

    shim = a_shim(tmp_path, announce=1)
    assert A.of(shim).enabled
    greet(shim, {"announce": 0})
    assert not A.of(shim).enabled


def test_other_settings_leave_the_snapshot_alone(proj):
    before = S.path(proj).stat().st_mtime_ns
    run_cli(proj, "config", "schedule.max_parallel_max", "3", "--local")
    assert S.path(proj).stat().st_mtime_ns == before


def test_only_the_limits_of_a_snapshot_are_replaced(proj):
    old = S.read(proj)
    by_hand(proj, "auto")
    assert MS.refresh_limits(proj) and not MS.refresh_limits(proj), "once is enough"
    new = S.read(proj)
    assert {k: v for k, v in new.items() if k != "limits"} == {
        k: v for k, v in old.items() if k != "limits"
    }


def offers(repo) -> bool:
    """Whether a new connection is told, at `initialize`, that it will hear of changed tools."""
    seen = {}
    work(repo, seen)
    return seen[1]["capabilities"]["tools"]["listChanged"]


def test_what_is_offered_follows_the_setting_of_announcing(proj):
    """The snapshot says it twice: in the settings, and to the client in the capabilities."""
    assert offers(proj)
    run_cli(proj, "config", "mcp.announce_list_changed", "false", "--local")
    assert not offers(proj)
    run_cli(proj, "config", "mcp.announce_list_changed", "true", "--local")
    assert offers(proj)


def test_a_whole_snapshot_written_meanwhile_is_not_lost(proj, monkeypatch):
    by_hand(proj, "auto")
    real, reading, done = MS.limits, threading.Event(), []

    def slow(repo):
        reading.set()
        time.sleep(0.4)
        return real(repo)

    monkeypatch.setattr(MS, "limits", slow)
    partial = threading.Thread(target=MS.refresh_limits, args=(proj,))
    partial.start()
    assert reading.wait(10)
    newer = {**S.read(proj), "instructions": "newer"}
    whole = threading.Thread(target=lambda: done.append(MS.write(proj, S.dumps(newer))))
    whole.start()
    partial.join(20)
    whole.join(20)
    monkeypatch.undo()
    assert done and S.read(proj)["instructions"] == "newer"
    MS.refresh_limits(proj)
    assert cached(proj) == L.RESTART_AUTO and S.read(proj)["instructions"] == "newer"


def test_a_whole_snapshot_ends_with_the_settings_of_now(proj, monkeypatch):
    """It was built before the setting changed, and is written after."""
    from ddflow.surfaces import ifacesnap
    from ddflow.surfaces.mcp import Server

    real = ifacesnap.build

    def build(server, **kw):
        data = real(server, **kw)
        by_hand(proj, "auto")
        return data

    monkeypatch.setattr(ifacesnap, "build", build)
    ifacesnap.write(Server(proj), instructions="x")
    assert cached(proj) == L.RESTART_AUTO


def initialized(tmp_path, offered):
    from ddflow.mcpshim import announce as A

    shim = a_shim(tmp_path, announce=int(offered is not False))
    shim.out = io.StringIO()
    a = A.of(shim)
    tools = {} if offered is None else {"listChanged": offered}
    caps = {"tools": tools}
    shim.write(
        {"id": 1, "result": {"protocolVersion": "x", "serverInfo": {}, "capabilities": caps}}
    )
    return shim, a


def test_a_connection_is_not_told_of_what_it_was_not_offered(tmp_path):
    shim, a = initialized(tmp_path, False)
    greet(shim, {"announce": 1})
    assert not a.enabled, "it was told at the start that it would hear nothing"
    shim, a = initialized(tmp_path, True)
    greet(shim, {"announce": 1})
    assert a.enabled
    shim, a = initialized(tmp_path, None)
    assert a.enabled, "a server that does not say: the setting decides"


def test_a_modern_client_is_offered_it_by_discover(tmp_path):
    """The 2026-07-28 protocol has no `initialize`: `server/discover` says what is offered."""
    from ddflow.mcpshim import announce as A

    shim = a_shim(tmp_path, announce=0)
    shim.out = io.StringIO()
    a = A.of(shim)
    ST.hold(tmp_path, {"kept": True})
    caps = {"tools": {"listChanged": False}}
    shim.write({"id": 1, "result": {"supportedVersions": ["2026-07-28"], "capabilities": caps}})
    greet(shim, {"announce": 1})
    assert a.offered is False and not a.enabled
    assert list((tmp_path / ST.REGISTRY).glob("*.tools")), "asking again keeps the tools it has"


@pytest.mark.parametrize("told", [L.RESTART_OFF, L.RESTART_AUTO])
def test_a_restart_turned_off_at_the_last_moment_is_not_done(tmp_path, monkeypatch, told):
    """The setting arrives after the shim decided, while the old worker is drained."""
    shim = a_shim(tmp_path, hard_restart=L.RESTART_AUTO)
    shim.out = io.StringIO()
    done = []

    def replace(*args):
        done.append(args)
        raise OSError("a real one does not come back")

    shim.restart.host = shim.restart.host._replace(replace=replace)
    monkeypatch.setattr(ST, "own_settled", lambda _root: True)
    now = ST.stamp(ST.own_scan(shim.src_root))

    def drained(_shim, old):
        shim.retiring.remove(old)
        greet(shim, {"hard_restart": told})

    monkeypatch.setattr(RS.RT, "retire", drained)
    shim.worker = type("W", (), {"dead": True})()
    shim.restart.replace(now)
    assert bool(done) == (told != L.RESTART_OFF), "only when it was turned off meanwhile"


@pytest.mark.parametrize("why", ["setting", "initialize"])
def test_a_notice_that_waits_is_dropped_when_announcing_ends(tmp_path, why):
    """A notice is held a moment, to send one for a burst. What changed by then counts."""
    shim, a = initialized(tmp_path, True)
    a.modern = False
    a.request()
    assert a.quiet is not None
    if why == "setting":
        greet(shim, {"announce": 0})
    else:
        a.offered = False
    shim.out.truncate(0)
    a.flush()
    assert "list_changed" not in shim.out.getvalue()
    assert a.quiet is None and a.cap is None and a.wait is None and not a.watching


@pytest.mark.parametrize("offered", [True, False, None])
def test_a_restart_in_place_carries_what_was_offered(tmp_path, offered):
    old, _a = initialized(tmp_path, offered)
    state = json.loads(RS.dumps(old.restart.state()))
    new = a_shim(tmp_path)
    new.restart.adopt(state)
    assert json.loads(RS.dumps(new.restart.state())) == state, "else the restart is refused"
    greet(new, {"announce": 1})
    from ddflow.mcpshim import announce as A

    assert A.of(new).enabled == (offered is not False)


def test_no_snapshot_or_a_damaged_one_is_no_failure(proj):
    S.path(proj).write_text("{")
    assert not MS.refresh_limits(proj)
    S.path(proj).unlink()
    assert not MS.refresh_limits(proj) and not S.path(proj).exists()
    assert run_cli(proj, "config", KEY, "auto", "--local")[0] == 0


def test_turning_the_restart_off_stops_it_on_a_running_connection(install):  # noqa: F811
    """The shim began with `auto`. Changed code comes with a new worker first, which says `off`."""
    run_cli(install.repo, "config", KEY, "auto", "--local")
    c = install.connect(LISTS_AGAIN)
    c.call()
    run_cli(install.repo, "config", KEY, "off", "--local")
    shim_changed(install.pkg)
    end = time.monotonic() + ST.SETTLE_NS / 1e9 + 6
    while time.monotonic() < end:
        c.call()
        assert c.ask("ping") == {}, "it restarted itself all the same"
        time.sleep(0.1)
    assert "restart your agent" in c.err.read_text()
    assert install.judgement(c)["class"] == "hard"
