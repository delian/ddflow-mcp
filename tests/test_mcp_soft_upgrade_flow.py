"""SU-upgrade-integration: `ddflow upgrade --apply` asks the running MCP servers to take the new code.

Live: a shim of the test's own (a copy of the package in a temp directory) and the real
`ddflow upgrade`. Nothing here looks for, signals or restarts a server the test did not start.
"""

from __future__ import annotations

import importlib
import json
import os
import time

import pytest
from hard_restart_support import DONE, LONG_ENOUGH, NEW_PING, OLD_PING

from ddflow import api
from ddflow.api.setup import upgrade_live as UL
from ddflow.mcpshim import restart as RS
from ddflow.mcpshim import stale as ST

pytest_plugins = ("hard_restart_support",)
pytestmark = pytest.mark.skipif(os.name != "posix", reason="a process is replaced in place")


def _upgrade(c):
    out = api.upgrade(c.repo, apply="all")
    [row] = out.data["servers"]
    assert row["pid"] == c.proc.pid
    return row


def _calls_until(c, want, seconds=20):
    """Keep calling: an idle server looks at nothing."""
    end = time.monotonic() + seconds
    while c.call("ping") != want:
        assert time.monotonic() < end, c.err.read_text()
        c.call()
        time.sleep(0.1)


@pytest.mark.parametrize("swap", [1, 0])
def test_on_upgrade_restarts_after_the_command_and_not_before(client, swap):
    c = client(RS.ON_UPGRADE, stale_swap=swap)
    c.call()
    c.new_code()
    c.call()  # it finds the change, and swaps its worker
    time.sleep(LONG_ENOUGH)
    c.call()
    assert c.call("ping") == {}, "nobody ran the upgrade yet"
    [row] = UL.servers(c.repo)
    assert row["class"] == UL.HARD and "ddflow upgrade --apply" in row["why"]
    row = _upgrade(c)
    assert row["class"] == UL.SOFT and "restarts itself" in row["why"]
    _calls_until(c, {"new": True})
    c.said(DONE)
    c.call()  # its new worker is there, and on record
    assert [r["class"] for r in UL.servers(c.repo)] == [UL.CURRENT]
    assert _upgrade(c)["class"] == UL.CURRENT
    c.call()
    time.sleep(LONG_ENOUGH)
    c.call()
    assert c.err.read_text().count(DONE) == 1, "asking again with nothing new changes nothing"


def test_a_restart_in_place_keeps_what_the_client_holds(client):
    """The client does not list its tools again: what it was given before still stands."""
    c = client(RS.AUTO)
    c.call()
    kept = {"connection": c.record()["connection"], "client": {}, "env": {}, "tools": []}
    kept |= {
        "modern": False,
        "announce": True,
        "protocol": "",
        "listening": False,
    }  # (the fixture's worker lists no tools)
    (c.repo / ST.REGISTRY / f"{c.proc.pid}.tools").write_text(json.dumps(kept))
    before = ST.held(c.repo, c.record())
    assert before == kept
    c.new_code()
    _calls_until(c, {"new": True})
    c.said(DONE)
    c.call()
    assert ST.held(c.repo, c.record()) == before


def test_code_that_came_after_the_command_is_not_covered_by_it(client):
    c = client(RS.ON_UPGRADE)
    c.call()
    c.new_code()
    _upgrade(c)
    c.new_code(NEW_PING, OLD_PING.replace("{}}", '{"other": True}}'))
    for _ in range(3):
        c.call()
        time.sleep(LONG_ENOUGH / 2)
    assert c.call("ping") == {}, "that code was never applied"
    _upgrade(c)
    _calls_until(c, {"other": True})


def test_code_that_comes_while_the_asked_restart_waits_is_not_started(client, tmp_path):
    """The command was about the code of its moment; a running call held the restart back."""
    c, go = client(RS.ON_UPGRADE, stale_swap=0), tmp_path / "go"
    c.call()
    c.new_code()
    _upgrade(c)
    held = c.send("tools/call", hold=str(go))  # it finds the request, and holds the restart
    time.sleep(LONG_ENOUGH)
    c.new_code(NEW_PING, OLD_PING.replace("{}}", '{"other": True}}'))
    go.write_text("")
    assert c.recv()["id"] == held
    for _ in range(3):
        c.call()
        time.sleep(LONG_ENOUGH / 2)
    assert c.call("ping") == {} and DONE not in c.err.read_text()
    _upgrade(c)
    _calls_until(c, {"other": True})


@pytest.mark.parametrize("mode", [RS.ON_UPGRADE, RS.AUTO])
def test_a_server_that_may_not_try_even_once_is_hard_and_says_why(client, mode):
    c = client(mode, restart_max=0)
    c.call()
    c.new_code()
    row = _upgrade(c)
    assert row["class"] == UL.HARD and "shim_restart_max" in row["why"]
    c.call()
    assert c.call("ping") == {}


def test_off_ignores_the_command(client):
    c = client(RS.OFF)
    c.call()
    c.new_code()
    row = _upgrade(c)
    assert row["class"] == UL.HARD and "ddflow upgrade" not in row["why"]
    c.call()
    time.sleep(LONG_ENOUGH)
    c.call()
    assert c.call("ping") == {} and DONE not in c.err.read_text()


def test_new_code_that_fails_its_check_leaves_the_old_shim_and_is_hard_again(client):
    c = client(RS.ON_UPGRADE)
    c.call()
    c.new_code("import json\n", "import json\n)\n")
    _upgrade(c)
    end = time.monotonic() + 30
    while "the old shim keeps serving" not in c.err.read_text():
        assert time.monotonic() < end, c.err.read_text()
        c.call()
        time.sleep(0.1)
    [row] = UL.servers(c.repo)
    assert row["class"] == UL.HARD and "SyntaxError" in row["why"]
    assert c.call("ping") == {}


def test_auto_needs_no_command_and_the_report_says_so(client):
    c = client(RS.AUTO)
    c.call()
    c.new_code()
    [row] = UL.servers(c.repo)
    assert row["class"] == UL.SOFT and "restarts itself" in row["why"]


@pytest.mark.parametrize(
    ("returns", "asks"),
    [
        (None, False),
        ({"failed": 1, "exit": 1}, False),
        ({"refused": 1, "exit": 3}, False),
        ({"unavailable": 1, "exit": 2}, True),
        ({}, True),
    ],
    ids=["raises", "failed", "refused", "a step could not run", "applied"],
)
def test_only_an_upgrade_that_went_through_asks(tmp_path, monkeypatch, returns, asks):
    upg = importlib.import_module("ddflow.api.setup.upgrade")  # (the package has a function of it)
    asked = []
    monkeypatch.setattr(upg, "ask_servers", asked.append)

    def apply(*_a, **_kw):
        if returns is None:
            raise ValueError("no")
        done = {k: [] for k in upg._APPLIED_FIELDS} | {"text": "", "exit": 0}
        return done | {"failed": 0, "refused": 0, "unavailable": 0} | returns

    monkeypatch.setattr(upg.UA, "apply", apply)
    (tmp_path / ".git").mkdir()
    assert api.upgrade(tmp_path, apply="all").exit == (
        1 if returns is None else returns.get("exit", 0)
    )
    assert bool(asked) == asks


@pytest.mark.parametrize("text", ["", "x" * 50_000, "\udcff", "{}", "0123456789ab extra"])
def test_a_note_that_is_no_note_asks_nothing(tmp_path, text):
    path = tmp_path / ST.REGISTRY / ST.ASKED
    path.parent.mkdir(parents=True)
    path.write_bytes(text.encode("utf-8", "surrogateescape"))
    assert not ST.asked(tmp_path, "0123456789ab")
    assert ST.survey(tmp_path) == ([], [], 0), "it is no record of a server"
    ST.ask(tmp_path, {"0123456789ab"})
    assert ST.asked(tmp_path, "0123456789ab") and not ST.asked(tmp_path, "ba9876543210")


def test_a_damaged_record_beside_it_keeps_no_server_from_being_asked(tmp_path):
    """The upgrade is done by then: it may not end in an error, nor leave the others out."""
    src = tmp_path / "pkg"
    (src / "mcpshim").mkdir(parents=True)
    (src / "mcpshim" / "shim.py").write_text("S = 1\n")
    ST.record(tmp_path, src, {}, True, ST.own_scan(src))
    [good] = ST.survey(tmp_path)[0]
    bad = {**good, "src_root": "a\0b"}
    for found in ([bad, good], [good, bad], [bad]):
        (tmp_path / ST.REGISTRY / ST.ASKED).unlink(missing_ok=True)
        with pytest.MonkeyPatch.context() as m:
            m.setattr(ST, "survey", lambda _repo, found=found: (found, [], 0))
            UL.ask(tmp_path)
        assert ST.asked(tmp_path, ST.stamp(ST.own_scan(src))) == (good in found)


def test_no_running_server_leaves_no_note(tmp_path):
    UL.ask(tmp_path)
    assert not (tmp_path / ST.REGISTRY).exists()


def test_a_note_that_cannot_be_written_is_said_not_raised(client, monkeypatch):
    c = client(RS.ON_UPGRADE)
    c.call()
    c.new_code()

    def full(*_a):
        raise OSError("no space")

    monkeypatch.setattr(ST, "ask", full)
    assert _upgrade(c)["class"] == UL.HARD
