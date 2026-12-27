"""SU-announce: a swap that changes the interface digest is announced to the client.

Fixture workers (tests/fixtures/mcp_shim/fake_worker.py), temp projects and a raw JSON-RPC
client only: no LLM, no real agent. Legacy revisions get `notifications/tools/list_changed`
(and `prompts/list_changed`, best effort); 2026-07-28 gets `subscriptions/listen`, with only the
types the client asked for; bursts are debounced; the client's capability is learned by the
observation state machine (one re-fetch within the window = honours, two silent notifications
in different sessions = ignores, a later re-fetch overrides, a probe only ever stores
`probe-silent`).
"""

from __future__ import annotations

import json
import os
import queue
import sys
import threading
import time
from pathlib import Path

import pytest
from _wait import wait_until

from ddflow.api.reporting.mcpfresh import _doctor_notes
from ddflow.mcpshim import announce as A
from ddflow.mcpshim import shim as SH
from ddflow.mcpshim import swap as SW
from ddflow.surfaces import mcp_protocol as P

ROOT = Path(__file__).resolve().parents[1]
FAKE = str(ROOT / "tests" / "fixtures" / "mcp_shim" / "fake_worker.py")
FAST = {
    "restart_max": 2,
    "restart_window_s": 60.0,
    "hello_timeout_s": 3.0,
    "drain_timeout_s": 3.0,
    "observe_timeout_s": 0.6,
}
TOOLS, PROMPTS = "notifications/tools/list_changed", "notifications/prompts/list_changed"
MODERN = "2026-07-28"
META = {
    "io.modelcontextprotocol/protocolVersion": MODERN,
    "io.modelcontextprotocol/clientCapabilities": {},
}


class Conn:
    """A raw client on a shim whose worker is the fixture; `swap` changes the worker's digest."""

    def __init__(self, tmp_path, *, limits=None, mode=""):
        repo = tmp_path / "proj"
        repo.mkdir(exist_ok=True)
        self.env = {**os.environ, "FAKE_MODE": mode}
        self.shim = SH.Shim(
            repo, [sys.executable, FAKE], limits={**FAST, **(limits or {})}, env=self.env
        )
        self.n = 0
        self.seen: list = []
        in_r, in_w = os.pipe()
        out_r, out_w = os.pipe()
        self.stdin = os.fdopen(in_w, "w", encoding="utf-8")
        self.stdout = os.fdopen(out_r, "r", encoding="utf-8")
        self.got: queue.Queue = queue.Queue()

        def serve():
            reader = os.fdopen(in_r, "r", encoding="utf-8")
            writer = os.fdopen(out_w, "w", encoding="utf-8")
            try:
                self.shim.run(reader, writer)
            finally:
                writer.close()

        self.t = threading.Thread(target=serve, daemon=True)
        self.t.start()
        threading.Thread(target=self._pump, daemon=True).start()

    def _pump(self):
        for line in self.stdout:
            self.got.put(json.loads(line))
        self.got.put(None)

    def send(self, method, params=None, *, notify=False):
        msg = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            msg["params"] = params
        if not notify:
            self.n += 1
            msg["id"] = self.n
        self.stdin.write(json.dumps(msg) + "\n")
        self.stdin.flush()
        return self.n

    def recv(self, timeout=10):
        item = self.got.get(timeout=timeout)
        assert item is not None, "the shim closed the connection"
        return item

    def reply(self, rid):
        """The answer to request `rid`, with every notification before it set aside."""
        while True:
            m = self.recv()
            if m.get("id") == rid:
                return m
            self.seen.append(m)

    def hello(self, name="claude-code", version="2.1.296"):
        self.seen = []
        rid = self.send(
            "initialize",
            {"protocolVersion": "2025-06-18", "clientInfo": {"name": name, "version": version}},
        )
        self.reply(rid)
        self.send("notifications/initialized", notify=True)

    def notes(self, secs=1.5):
        """Every notification that arrives within `secs` (after the ones already set aside)."""
        out, self.seen = list(self.seen), []
        end = time.monotonic() + secs
        while time.monotonic() < end:
            try:
                m = self.got.get(timeout=max(0.01, end - time.monotonic()))
            except queue.Empty:
                break
            if m is not None:
                out.append(m)
        return out

    def swap(self, digest="e" * 64):
        self.env = {**self.env, "FAKE_DIGEST": digest}
        return SW.hot_swap(self.shim, env=self.env)

    def close(self):
        try:
            self.stdin.close()
        except OSError:
            pass
        self.t.join(15)


@pytest.fixture
def conn(tmp_path):
    made = []

    def make(**kw):
        c = Conn(tmp_path, **kw)
        made.append(c)
        c.send("ping")
        c.reply(c.n)
        return c

    yield make
    for c in made:
        c.close()


def methods(notes):
    return [m.get("method") for m in notes]


# -- the falsifier: before this task nothing was announced -----------------------------------


def test_a_digest_changing_swap_sends_list_changed_to_a_legacy_client(conn):
    c = conn()
    c.hello()
    c.send("x/y")
    c.reply(c.n)  # the first worker is up with digest d...d
    res = c.swap()
    assert res["ok"] and res["digest_changed"] is True
    got = methods(c.notes())
    assert TOOLS in got, f"the client was told nothing about the changed interface: {got}"
    assert got.count(TOOLS) == 1 and got.count(PROMPTS) <= 1


def test_the_tools_list_ttl_is_short_and_keyed_by_the_digest_not_one_hour():
    reply = P.ok(1, {"tools": []})
    out = P.modernize("tools/list", reply, ttl_ms=30_000, digest="abc")
    assert out["result"]["ttlMs"] == 30_000, "was the fixed 3,600,000 ms"
    assert out["result"]["_meta"][P.META_DIGEST] == "abc"
    old = P.modernize("tools/list", P.ok(1, {"tools": []}))
    assert old["result"]["ttlMs"] == 3_600_000, "no announce setting: the fixed hour stays"
    other = P.modernize("resources/list", P.ok(1, {"resources": []}), ttl_ms=30_000, digest="abc")
    assert other["result"]["ttlMs"] == 3_600_000, "only the tool list's ttl is replaced"


def test_capabilities_say_list_changed_only_when_asked():
    assert P.capabilities()["tools"] == {"listChanged": False}
    on = P.capabilities(list_changed=True)
    assert on["tools"] == {"listChanged": True} and on["prompts"] == {"listChanged": True}
    assert on["resources"] == {"listChanged": False}, "resources are never announced"
    assert P.initialize_result("2025-06-18", "x", list_changed=True)["capabilities"] == on
    assert P.discover("x", list_changed=True)["capabilities"] == on


# -- what is announced, to whom ---------------------------------------------------------------


def test_an_unchanged_digest_announces_nothing(conn):
    c = conn()
    c.hello()
    c.send("x/y")
    c.reply(c.n)
    res = c.swap("d" * 64)
    assert res["ok"] and res["digest_changed"] is False
    assert c.notes(0.8) == []
    assert "announce" not in res or res["announce"]["announced"] is False


def test_a_client_known_to_ignore_it_is_not_announced_to_and_is_hard(conn):
    c = conn()
    c.hello("codex-mcp-client", "1.0")
    c.send("x/y")
    c.reply(c.n)
    res = c.swap()
    assert c.notes(0.8) == [], "a client that ignores list_changed gets no notification"
    assert res["announce"]["announced"] is False
    assert res["announce"]["verdict"] == "hard" and res["announce"]["restart_notice"] is True
    assert res["announce"]["capability"] == "ignores"


def test_an_unknown_client_is_announced_to_so_that_it_can_be_observed(conn):
    c = conn()
    c.hello("a-client-nobody-has-heard-of", "0.1")
    c.send("x/y")
    c.reply(c.n)
    res = c.swap()
    assert TOOLS in methods(c.notes(1.0))
    assert res["announce"]["announced"] is True and res["announce"]["capability"] == "unknown"


def test_the_feature_can_be_turned_off(conn):
    c = conn(limits={"announce": 0})
    c.hello()
    c.send("x/y")
    c.reply(c.n)
    res = c.swap()
    assert c.notes(0.8) == []
    assert res["announce"]["announced"] is False and res["announce"]["reason"] == "disabled"


def test_a_burst_of_swaps_is_one_notification_per_type(conn):
    c = conn()
    c.hello()
    c.send("x/y")
    c.reply(c.n)
    ann = A.of(c.shim)
    for _ in range(3):  # three swaps landing inside one quiet window
        assert ann.on_swap({"ok": True, "digest_changed": True})["announced"] is True
    got = methods(c.notes(1.5))
    assert got.count(TOOLS) == 1 and got.count(PROMPTS) == 1, f"coalesced: {got}"


def test_debounce_knowledge_per_client():
    assert A.debounce_for({"name": "Cline"}) == (0.3, 2.0)
    assert A.debounce_for({"name": "opencode"})[0] == 0.1
    assert A.debounce_for({"name": "anything-else"}) == A.DEFAULT_DEBOUNCE
    assert A.debounce_for(None) == A.DEFAULT_DEBOUNCE


# -- 2026-07-28: subscriptions/listen, opt-in types only ---------------------------------------


def listen(c, **flags):
    rid = c.send("subscriptions/listen", {"_meta": META, "notifications": flags})
    return rid


def test_listen_is_acknowledged_with_the_subset_and_only_requested_types_are_sent(conn):
    c = conn()
    rid = listen(c, toolsListChanged=True, resourcesListChanged=True)
    ack = c.recv()
    assert ack["method"] == "notifications/subscriptions/acknowledged"
    assert ack["params"]["_meta"][A.SUB_ID] == rid
    assert ack["params"]["notifications"] == {"toolsListChanged": True}, "no resources"
    c.send("x/y", {"_meta": META})
    c.reply(c.n)
    c.swap()
    got = c.notes(1.2)
    assert methods(got) == [TOOLS], f"prompts were not requested: {methods(got)}"
    assert got[0]["params"]["_meta"][A.SUB_ID] == rid
    assert not any(m.get("id") == rid for m in got), "the listen request stays open"


def test_a_listen_without_the_tools_type_gets_no_tools_notification(conn):
    c = conn()
    listen(c, promptsListChanged=True)
    c.recv()
    c.send("x/y", {"_meta": META})
    c.reply(c.n)
    c.swap()
    assert methods(c.notes(1.2)) == [PROMPTS]


def test_a_modern_client_without_a_listen_is_sent_nothing(conn):
    c = conn()
    c.send("x/y", {"_meta": META})
    c.reply(c.n)
    res = c.swap()
    assert c.notes(0.8) == []
    assert res["announce"]["announced"] is False


def test_a_cancelled_listen_stops_its_notifications(conn):
    c = conn()
    rid = listen(c, toolsListChanged=True)
    c.recv()
    c.send("notifications/cancelled", {"requestId": rid}, notify=True)
    c.send("x/y", {"_meta": META})
    c.reply(c.n)
    c.swap()
    assert c.notes(0.8) == []


def test_a_listen_with_tools_is_itself_a_negotiated_honours_signal(conn):
    c = conn()
    c.send("initialize", {"clientInfo": {"name": "codex-mcp-client"}})  # a table `ignores` row
    c.reply(c.n)
    listen(c, toolsListChanged=True)
    c.recv()
    assert A.of(c.shim).capability() == "honours"


def test_a_malformed_listen_is_an_error_not_a_subscription(conn):
    c = conn()
    rid = c.send("subscriptions/listen", {"_meta": META, "notifications": "all"})
    r = c.reply(rid)
    assert r["error"]["code"] == -32602
    rid = c.send("subscriptions/listen", {"notifications": {"toolsListChanged": True}})
    assert c.reply(rid)["error"]["code"] == -32602, "the protocol version is required"


# -- the observation state machine -------------------------------------------------------------

INFO = {"name": "a-client-nobody-has-heard-of", "version": "1"}


def test_one_refetch_makes_an_unknown_client_honouring():
    o = A.Observations()
    assert o.state(INFO) is None
    o.refetched(INFO)
    assert o.state(INFO) == "honours"


def test_two_silent_notifications_in_different_sessions_make_it_ignoring():
    o = A.Observations(silent_sessions=2)
    o.silent(INFO, "s1")
    o.silent(INFO, "s1")
    assert o.state(INFO) is None, "the same session twice is one silence"
    o.silent(INFO, "s2")
    assert o.state(INFO) == "ignores"


def test_a_later_refetch_overrides_ignores():
    o = A.Observations(silent_sessions=2)
    o.silent(INFO, "s1")
    o.silent(INFO, "s2")
    o.refetched(INFO)
    assert o.state(INFO) == "honours"


def test_a_probe_is_only_ever_probe_silent_and_never_counts():
    o = A.Observations(silent_sessions=1)
    o.probe_silent(INFO)
    assert o.state(INFO) is None, "probe-silent is not a verdict"
    assert o.raw(INFO)["state"] == A.PROBE_SILENT
    o.refetched(INFO)
    assert o.state(INFO) == "honours"
    o.probe_silent(INFO)
    assert o.state(INFO) == "honours", "a probe never downgrades"


def test_a_verified_table_row_is_never_overridden_by_silence():
    o = A.Observations(silent_sessions=1)
    cc = {"name": "claude-code", "version": "2.1.296"}
    o.silent(cc, "s1")
    assert o.state(cc) is None, "a verified honours row stays; the contradiction is logged"


def test_the_store_is_pluggable_and_survives_the_object():
    store: dict = {}
    A.Observations(store).refetched(INFO)
    assert A.Observations(store).state(INFO) == "honours"


def test_a_refetch_within_the_window_records_honours(conn):
    c = conn(limits={"observe_timeout_s": 30.0})
    c.hello("a-client-nobody-has-heard-of", "0.1")
    c.send("x/y")
    c.reply(c.n)
    c.swap()
    assert TOOLS in methods(c.notes(0.5))
    c.send("tools/list")
    c.reply(c.n)
    ann = A.of(c.shim)
    assert (
        ann.observations.state({"name": "a-client-nobody-has-heard-of", "version": "0.1"})
        == "honours"
    )
    assert ann.unacknowledged is False


def test_silence_in_the_window_is_recorded_and_a_late_refetch_overrides(conn):
    c = conn(limits={"observe_timeout_s": 0.3, "observe_silent_sessions": 1})
    c.hello("a-client-nobody-has-heard-of", "0.1")
    c.send("x/y")
    c.reply(c.n)
    c.swap()
    ann = A.of(c.shim)
    info = {"name": "a-client-nobody-has-heard-of", "version": "0.1"}
    wait_until(lambda: ann.observations.state(info) == "ignores")  # the window closed silent
    assert ann.unacknowledged is True
    c.send("tools/list")
    c.reply(c.n)
    assert ann.observations.state(info) == "honours" and ann.unacknowledged is False


def test_a_window_that_opens_late_is_still_recorded_as_silence(conn, monkeypatch):
    """B4ec8773e3b: a loaded host opens the window late; the test must wait for the record,
    not assume it is there after a fixed drain."""
    monkeypatch.setattr(A, "DEFAULT_DEBOUNCE", (1.2, 2.0))
    test_silence_in_the_window_is_recorded_and_a_late_refetch_overrides(conn)


CC = {"name": "claude-code", "version": "2.1.400"}


def subscribed(conn, window, **types):
    """A 2026-07-28 connection of a client its table row vouches for, with a listen stream."""
    c = conn(limits={"observe_timeout_s": window})
    rid = c.send(
        "subscriptions/listen",
        {
            "_meta": {**META, "io.modelcontextprotocol/clientInfo": CC},
            "notifications": types or {"toolsListChanged": True},
        },
    )
    c.recv()
    c.send("x/y", {"_meta": META})
    c.reply(c.n)
    return c, A.of(c.shim), rid


def doctor(c):
    return [n for n in _doctor_notes(c.shim.repo) if "did not list it again" in n]


def test_a_subscriber_that_does_not_list_again_is_silent_and_doctor_says_so(conn):
    for i in range(2):
        c, ann, _ = subscribed(conn, 0.3)
        assert doctor(c) == []
        c.swap()
        wait_until(lambda ann=ann, n=i + 1: len(ann.observations.raw(CC)["sessions"]) == n)
        assert ann.unacknowledged is True and ann.capability() == "honours"
    assert "2.1.400" in doctor(c)[0]
    c.send("tools/list", {"_meta": META})
    c.reply(c.n)
    assert doctor(c) == [] and ann.unacknowledged is False


def test_a_subscriber_told_of_prompts_only_is_not_expected_to_list_its_tools(conn):
    c, ann, _ = subscribed(conn, 0.1, promptsListChanged=True)
    c.swap()
    assert methods(c.notes(1.2)) == [PROMPTS]
    assert ann.watching is False and ann.observations.raw(CC) == {}


def test_a_subscriber_that_left_within_the_window_was_not_silent(conn):
    c, ann, rid = subscribed(conn, 30.0)
    c.swap()
    wait_until(lambda: ann.watching)
    c.send("notifications/cancelled", {"requestId": rid}, notify=True)
    wait_until(lambda: not ann.subs)
    ann.wait.cancel()
    ann.silent()  # the window ends
    assert ann.observations.raw(CC)["sessions"] == [] and ann.unacknowledged is False


def test_no_handshake_probe_exists_in_the_shim_path(conn):
    """Behaviour, not text: nothing is sent after `initialized`, whatever the client is."""
    c = conn()
    c.hello("a-client-nobody-has-heard-of", "0.1")
    assert c.notes(1.0) == [], "a list_changed right after initialized would be a probe"
    src = (ROOT / "ddflow" / "mcpshim" / "announce.py").read_text(encoding="utf-8")
    assert "notifications/initialized" not in src, "the announcer must not react to initialized"


def test_a_client_response_is_not_a_request_and_does_not_break_the_loop(conn):
    c = conn()
    c.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 7, "result": {"roots": []}}) + "\n")
    c.stdin.flush()
    assert A.of(c.shim).intercept({"id": 7, "result": {}}) is False
    c.send("ping")
    assert c.reply(c.n)["result"] == {}


def test_a_second_notification_replaces_the_pending_observation_window(conn):
    c = conn(limits={"observe_timeout_s": 30.0})
    c.hello("a-client-nobody-has-heard-of", "0.1")
    ann = A.of(c.shim)
    ann.on_swap({"ok": True, "digest_changed": True})
    c.notes(0.5)
    first = ann.wait
    ann.on_swap({"ok": True, "digest_changed": True})
    c.notes(0.5)
    assert first is not None and ann.wait is not first
    assert not first.is_alive() or first.finished.is_set(), "the stale window was cancelled"


def test_every_swap_result_carries_the_decision(conn):
    c = conn()
    c.hello()
    c.send("x/y")
    c.reply(c.n)
    res = c.swap("d" * 64)  # unchanged digest
    assert res["announce"]["announced"] is False


def test_announce_has_no_clock_sleep_or_print():
    src = (ROOT / "ddflow" / "mcpshim" / "announce.py").read_text(encoding="utf-8")
    for banned in ("time.sleep", "time.time(", "time.monotonic", "print(", "import ddflow"):
        assert banned not in src, banned


# -- the worker behind the shim ---------------------------------------------------------------


def test_a_worker_behind_the_shim_declares_list_changed_and_a_short_ttl(tmp_path):
    import subprocess

    from ddflow.surfaces import worker as WK

    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    handle = WK.server_handler(tmp_path)
    conn = {"protocol": "", "client_info": {"name": "claude-code"}, "agent": ""}
    init = handle(
        conn, {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}, lambda _m: None
    )
    assert init["result"]["capabilities"]["tools"] == {"listChanged": True}
    meta = {**META, "io.modelcontextprotocol/clientInfo": {"name": "x", "version": "1"}}
    msg = {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {"_meta": meta}}
    res = handle({**conn, "protocol": ""}, msg, lambda _m: None)["result"]
    assert res["ttlMs"] == 30_000 and res["_meta"][P.META_DIGEST]
    again = handle(conn, msg, lambda _m: None)["result"]
    assert again["_meta"][P.META_DIGEST] == res["_meta"][P.META_DIGEST]
