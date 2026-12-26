"""B491003f1d3: once the interface changed, no list may come from the snapshot of the one before."""

from __future__ import annotations

import io
import json

import pytest

from ddflow.mcpshim import announce as AN
from ddflow.mcpshim import restart as RS
from ddflow.mcpshim import shim as SH
from ddflow.mcpshim import swap as SW

OLD = {"tools": [{"name": "old"}], "prompts": [{"name": "old"}]}


class Worker:
    """A current worker: it is ready at once and counts what it is sent."""

    dead, worker_proto = False, SW.WP.PROTO_MAJOR
    proc = type("Proc", (), {"pid": 1})()

    def __init__(self, digest: str):
        self.digest, self.sent = digest, []
        self.ready = type("Ready", (), {"wait": lambda _self, _timeout: True})()

    def send(self, frame):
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
    s.worker = Worker("one")
    RS.new_worker(s, s.worker)
    return s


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
    monkeypatch.setattr(SW, "Worker", lambda *_a: Worker(digest))
    assert SW.hot_swap(shim)["ok"]
    assert _asks(shim, method) == who


def test_after_a_worker_that_died_the_next_one_with_another_interface_answers(shim):
    shim.worker = Worker("two")
    RS.new_worker(shim, shim.worker)
    assert _asks(shim, "tools/list") == "worker"


def test_the_way_back_does_not_bring_the_old_snapshot_back(shim, monkeypatch):
    """It is not known which of the two the client listed last: only the worker is sure."""
    for digest in ("two", "one"):
        monkeypatch.setattr(SW, "Worker", lambda *_a, d=digest: Worker(d))
        assert SW.hot_swap(shim)["ok"]
    assert _asks(shim, "tools/list") == "worker"
