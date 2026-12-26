"""B491003f1d3: once the interface changed, no list may come from the snapshot of the one before."""

from __future__ import annotations

import io
import json
import subprocess
import threading

import pytest

from ddflow.mcpshim import announce as AN
from ddflow.mcpshim import shim as SH
from ddflow.mcpshim import snapshot as S
from ddflow.mcpshim import swap as SW
from ddflow.surfaces import worker as W
from ddflow.surfaces.mcp import _snapfast

OLD = {"tools": [{"name": "old"}], "prompts": [{"name": "old"}]}


class Worker:
    """A worker that answers the shim's hello at once and keeps what else it is sent."""

    dead, worker_proto = False, SW.WP.PROTO_MAJOR
    proc = type("Proc", (), {"pid": 1})()

    def __init__(self, shim, digest: str):
        self.shim, self.says, self.sent = shim, digest, []
        self.digest, self.ready = "", threading.Event()

    def send(self, frame):
        if frame == SW.WP.hello():
            self.shim.on_frame(self, SW.WP.worker_hello(digest=self.says, version="1"))
        else:
            self.sent.append(frame)
        return True


@pytest.fixture
def shim(tmp_path, monkeypatch):
    s = SH.Shim(tmp_path, ["none"], src_root=tmp_path, limits={"stale_swap": 0})
    s.snapshot, s.out = OLD, io.StringIO()
    monkeypatch.setattr(SW.ST, "record_worker", lambda *_a: None)
    monkeypatch.setattr(SW.ST, "note_own", lambda *_a: False)
    monkeypatch.setattr(SW.RT, "retire", lambda sh, old: sh.retiring.remove(old) or SW.RT.DRAINED)
    monkeypatch.setattr(AN.Announcer, "request", lambda _self: None)
    _starts(s, monkeypatch, "one")
    return s


def _starts(shim, monkeypatch, digest: str) -> None:
    """The first worker, or the one after a worker that died."""
    shim.worker = None
    monkeypatch.setattr(SH, "Worker", lambda *_a: Worker(shim, digest))
    assert shim.ensure_worker()[1] is None


def _swaps(shim, monkeypatch, digest: str) -> None:
    monkeypatch.setattr(SW, "Worker", lambda *_a: Worker(shim, digest))
    assert SW.hot_swap(shim)["ok"]


def _asks(shim, method: str) -> str:
    """Who answers a list: the snapshot, or the current worker."""
    before, shim.out = len(shim.worker.sent), io.StringIO()
    shim.route({"jsonrpc": "2.0", "id": 7, "method": method})
    said = shim.out.getvalue()
    if said:
        assert json.loads(said)["result"][method.split("/", maxsplit=1)[0]] == [{"name": "old"}]
        return "snapshot"
    assert len(shim.worker.sent) == before + 1
    return "worker"


@pytest.mark.parametrize("method", ["tools/list", "prompts/list"])
@pytest.mark.parametrize(("digest", "who"), [("two", "worker"), ("one", "snapshot")])
def test_after_a_swap_to_another_interface_the_worker_answers(
    shim, monkeypatch, method, digest, who
):
    """The client was just told that its list changed, and asks for the new one."""
    assert _asks(shim, method) == "snapshot"
    _swaps(shim, monkeypatch, digest)
    assert _asks(shim, method) == who


def test_after_a_worker_that_died_the_next_one_with_another_interface_answers(shim, monkeypatch):
    _starts(shim, monkeypatch, "two")
    assert _asks(shim, "tools/list") == "worker"


def test_the_way_back_does_not_bring_the_old_snapshot_back(shim, monkeypatch):
    """It is not known which of the two the client listed last: only the worker is sure."""
    for digest in ("two", "one"):
        _swaps(shim, monkeypatch, digest)
    assert _asks(shim, "tools/list") == "worker"


@pytest.mark.parametrize("comes", [_swaps, _starts])
def test_no_old_list_is_given_once_the_new_worker_is_current(shim, monkeypatch, comes):
    """The reader thread may ask at any moment of a swap in the background."""
    kept = []
    # the first thing after it became current; a list asked for here would wait for the start lock
    monkeypatch.setattr(SW.ST, "record_worker", lambda *_a: kept.append(shim.snapshot))
    comes(shim, monkeypatch, "two")
    assert kept == [None]
    assert _asks(shim, "tools/list") == "worker"


def _goes_after_one_read(shim, snap) -> None:
    """Another thread drops the snapshot between two reads of it."""

    class Going(type(shim)):
        reads = 0

        @property
        def snapshot(self):
            self.reads += 1
            return snap if self.reads == 1 else None

        @snapshot.setter
        def snapshot(self, _value):
            pass

    del shim.__dict__["snapshot"]
    shim.__class__ = Going


def test_a_snapshot_that_goes_while_a_list_is_answered_is_no_error(shim):
    _goes_after_one_read(shim, OLD)
    assert _asks(shim, "tools/list") == "snapshot"


@pytest.mark.parametrize(("more", "digest"), [({}, ""), ({"interface": "one"}, "one")])
def test_a_snapshot_that_goes_while_the_state_is_taken_is_no_error(shim, more, digest):
    """A hard restart is tried in a thread of its own, beside the swaps."""
    _goes_after_one_read(shim, {**OLD, **more})
    assert shim.restart.state()["digest"] == digest


def _initialized(tmp_path, monkeypatch, **more):
    """A shim that answered `initialize` from a snapshot; no worker was started."""
    shim = SH.Shim(tmp_path, ["none"], src_root=tmp_path, limits={"stale_swap": 0})
    shim.out, told = io.StringIO(), []
    data = {**OLD, "protocols": ["2025-11-25"], "capabilities": {}, "instructions": ""}
    data |= {"server_info": {"name": "d"}, "digest": "of one tier", **more}
    monkeypatch.setattr(shim, "servable", lambda _want: data)
    monkeypatch.setattr(SW.ST, "record_worker", lambda *_a: None)
    monkeypatch.setattr(SW.ST, "note_own", lambda *_a: False)
    monkeypatch.setattr(AN.Announcer, "capability", lambda _self: "honours")
    monkeypatch.setattr(AN.Announcer, "request", lambda _self: told.append(1))
    shim.initialize({"id": 1}, {"protocolVersion": "2025-11-25"})
    return shim, told


@pytest.mark.parametrize(
    ("digest", "who", "count"), [("now", "worker", 1), ("then", "snapshot", 0)]
)
def test_the_first_worker_is_compared_with_the_snapshot(tmp_path, monkeypatch, digest, who, count):
    """ddflow may have changed since the snapshot was written, before any worker was needed."""
    shim, told = _initialized(tmp_path, monkeypatch, interface="then")
    _starts(shim, monkeypatch, digest)
    assert _asks(shim, "tools/list") == who and len(told) == count


def test_a_snapshot_of_an_older_ddflow_names_no_interface_and_nobody_is_told(tmp_path, monkeypatch):
    """Nothing can be compared: a notice at every first call of a session would be a guess."""
    shim, told = _initialized(tmp_path, monkeypatch)
    _starts(shim, monkeypatch, "now")
    assert _asks(shim, "tools/list") == "snapshot" and told == []
    assert shim.restart.state()["digest"] == "", "after a restart it is told once"


def test_a_restart_hands_on_which_interface_the_snapshot_was_of(tmp_path, monkeypatch):
    shim, _told = _initialized(tmp_path, monkeypatch, interface="then")
    assert shim.restart.state()["digest"] == "then"


@pytest.mark.parametrize("through", ["worker", "a server without a shim"])
def test_every_snapshot_names_the_interface_a_workers_hello_names(tmp_path, through):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / ".ddflow").mkdir()
    (tmp_path / ".ddflow" / "config.toml").write_text("")
    params = {"protocolVersion": "2025-11-25", "clientInfo": {"name": "scripted"}}
    msg = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": params}
    if through == "worker":
        W.server_handler(tmp_path)({}, msg, lambda _note: None)
    else:
        server = W.Server(tmp_path)
        assert server.handle(msg) and _snapfast.write_after(server, server.snapshot_due)
        assert server.tier == W.Server(tmp_path).tier, "the live server is left alone"
    data = S.read(tmp_path)
    assert data is not None and data["interface"] == W.live_digest(tmp_path) != data["digest"]


@pytest.mark.parametrize("value", [1, None, ["x"]])
def test_an_interface_that_is_no_text_is_no_snapshot(tmp_path, value):
    data = {"form": S.FORM, "version": "1", "digest": "d", "tier": "all", "instructions": ""}
    data |= {"protocols": ["1"], "modern_protocols": [], "capabilities": {}, **OLD}
    data |= {"server_info": {"name": "d"}}
    assert S.problems({**data, "interface": "x"}) == []
    assert S.problems({**data, "interface": value})


def test_a_digest_that_cannot_be_computed_never_costs_the_answer(tmp_path, monkeypatch):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / ".ddflow").mkdir()
    (tmp_path / ".ddflow" / "config.toml").write_text("")

    def broken(_server):
        raise RuntimeError("no such surface")

    monkeypatch.setattr(W.D, "live_surfaces", broken)
    params = {"protocolVersion": "2025-11-25", "clientInfo": {"name": "scripted"}}
    msg = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": params}
    assert W.server_handler(tmp_path)({}, msg, lambda _note: None)["result"]["instructions"]
    assert S.read(tmp_path) is None
