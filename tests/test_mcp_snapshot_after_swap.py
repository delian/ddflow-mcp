"""B491003f1d3: once the interface changed, no list may come from the snapshot of the one before."""

from __future__ import annotations

import io
import json
import threading

import pytest

from ddflow.mcpshim import announce as AN
from ddflow.mcpshim import shim as SH
from ddflow.mcpshim import swap as SW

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


def test_a_snapshot_that_goes_while_it_is_read_is_no_error(shim):
    """Another thread drops it between the look whether it is there and the answer from it."""

    class Going(type(shim)):
        reads = 0

        @property
        def snapshot(self):
            self.reads += 1
            return OLD if self.reads == 1 else None

        @snapshot.setter
        def snapshot(self, _value):
            pass

    del shim.__dict__["snapshot"]
    shim.__class__ = Going
    assert _asks(shim, "tools/list") == "snapshot"
