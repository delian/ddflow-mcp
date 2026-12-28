"""SU-upgrade-class: what a changed tool list means for the client of a running MCP server.

The shim keeps the list its client was last given; `ddflow upgrade` compares it with the list the
code on disk gives, for that client. Real parts: a shim and its worker of the test's own, the tool
lists of this ddflow, the client table and the store of observations. A changed ddflow is played by
changing the kept list, as if the running server were the older one."""

from __future__ import annotations

import copy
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

from ddflow import api
from ddflow.api import upgrade_live as UL
from ddflow.mcpshim import announce as A
from ddflow.mcpshim import clientstore as CS
from ddflow.mcpshim import held as H
from ddflow.mcpshim import shim as SH
from ddflow.mcpshim import stale as ST
from ddflow.surfaces import ifacedigest as D
from ddflow.surfaces import ifacelive as IL
from ddflow.surfaces.ifaceview import client_view
from ddflow.surfaces.tools import profiles as P

GOVERNS = ("ddflow/surfaces/ifacelive.py", "ddflow/mcpshim/held.py")
ROOT = Path(__file__).resolve().parents[1]
HONOURS = {"name": "kilo", "version": "9.0"}
KEEPS_SCHEMA = {"name": "claude-code", "version": "2.1.400"}
IGNORES = {"name": "codex-mcp-client", "version": "1"}
NOBODY = {"name": "a-client-nobody-has-heard-of", "version": "1"}
MODERN = {
    "io.modelcontextprotocol/protocolVersion": "2026-07-28",
    "io.modelcontextprotocol/clientInfo": KEEPS_SCHEMA,
    "io.modelcontextprotocol/clientCapabilities": {},
}


@pytest.fixture
def proj(repo, monkeypatch):
    for k in [k for k in os.environ if k.startswith("DDFLOW_")]:
        monkeypatch.delenv(k)
    run_cli(repo, "init")
    UL.provide_client_view(client_view)  # as both doors do when they load the api
    return repo


class Client:
    """A scripted client on a real shim and worker of this code."""

    def __init__(self, repo, **env):
        self.n = 0
        self.proc = subprocess.Popen(
            [sys.executable, "-P", "-m", "ddflow.mcpshim.shim", "--repo", str(repo)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
            cwd=repo, env={**os.environ, "PYTHONPATH": str(ROOT), **env},
        )  # fmt: skip

    def ask(self, method, params=None):
        self.n += 1
        msg = {"jsonrpc": "2.0", "id": self.n, "method": method, "params": params or {}}
        self.proc.stdin.write(json.dumps(msg) + "\n")
        self.proc.stdin.flush()
        while True:
            got = json.loads(self.proc.stdout.readline())
            if got.get("id") == self.n:
                return got["result"]

    def hello(self, info):
        self.ask("initialize", {"protocolVersion": "2025-06-18", "clientInfo": info})

    def close(self):
        self.proc.stdin.close()
        self.proc.wait(30)


@pytest.fixture
def client(proj):
    made = []

    def make(**env):
        made.append(Client(proj, **env))
        return made[-1]

    yield make
    for c in made:
        c.close()


# -- the list a real server gave is the list this code gives ---------------------------------------


@pytest.mark.parametrize("tier", ["", "lean", "families", "all"])
def test_a_server_of_the_same_code_is_never_called_changed(proj, client, tier):
    c = client(**({"DDFLOW_MCP_TOOLS": tier} if tier else {}))
    c.hello(IGNORES)
    given = c.ask("tools/list")["tools"]
    c.ask("tools/call", {"name": "ddflow_help", "arguments": {}})  # its worker is on record
    [rec] = ST.survey(proj)[0]
    kept = ST.held(proj, rec)
    assert kept["tools"] == given and kept["client"] == IGNORES
    assert IL.view(proj)(kept)["rung"] == 1
    [row] = api.upgrade(proj, status=True).data["servers"]
    assert row["class"] == UL.CURRENT and row["client"] == "codex-mcp-client 1"
    assert "not compared" not in row["why"]


@pytest.mark.parametrize("output", ["off", "on"])
def test_a_modern_client_without_initialize_is_known_too(proj, client, output):
    """With output schemas on, its list has another form than an older client's."""
    c = client(DDFLOW_MCP_OUTPUT_SCHEMAS=output)
    given = c.ask("tools/list", {"_meta": MODERN})["tools"]
    c.ask("tools/call", {"name": "ddflow_help", "arguments": {}, "_meta": MODERN})
    [rec] = ST.survey(proj)[0]
    kept = ST.held(proj, rec)
    assert kept["tools"] == given and kept["client"]["name"] == "claude-code"
    assert IL.view(proj)(kept)["rung"] == 1


@pytest.mark.parametrize("protocol", ["2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25"])
def test_the_list_is_judged_in_the_revision_the_client_speaks(proj, client, protocol):
    """Older revisions have no output schemas, and their clients are not sent any."""
    run_cli(proj, "config", "mcp.output_schemas", "on", "--local")
    for _ in range(2):  # the second connection may be answered from the snapshot
        c = client()
        c.ask("initialize", {"protocolVersion": protocol, "clientInfo": IGNORES})
        given = c.ask("tools/list")["tools"]
        c.ask("tools/call", {"name": "ddflow_help", "arguments": {}})
        [rec] = ST.survey(proj)[0]
        kept = ST.held(proj, rec)
        assert kept["tools"] == given
        got = IL.view(proj)(kept)
        assert got["rung"] == 1, got
        c.close()


def names(repo, info, **env):
    held = {"client": info, "env": env, "modern": False, "protocol": ""}
    return [t["name"] for t in IL.tools(repo, held)]


def test_the_profile_is_chosen_by_the_servers_settings_not_by_mine(proj, monkeypatch):
    """`auto` narrows the list by a start budget. Whoever runs `ddflow upgrade` has an environment
    of its own: neither its limits nor the agent it is say anything of the server's client."""
    monkeypatch.setattr(P, "DEFAULT_PROFILE", "hot+families")  # something that can be narrowed
    wide, lean = names(proj, HONOURS), names(proj, HONOURS, DDFLOW_MCP_TOOLS="lean")
    assert len(wide) > len(lean)
    budget = {"DDFLOW_SESSION_CONTEXT_BUDGET_TOKENS": "5"}
    off = {
        "DDFLOW_MCP_PROFILE_LEAN_BUDGET_TOKENS": "0",
        "DDFLOW_MCP_PROFILE_MID_BUDGET_TOKENS": "0",
    }
    assert names(proj, HONOURS, **budget) == lean, "the server's own budget"
    assert names(proj, HONOURS, **budget, **off) == wide, "the server's own limits"
    for k, v in budget.items():
        monkeypatch.setenv(k, v)
    assert names(proj, HONOURS) == wide, "my budget is not the server's"
    monkeypatch.delenv("DDFLOW_SESSION_CONTEXT_BUDGET_TOKENS")
    run_cli(proj, "config", "session.context_budget", '{"claude": 5}', "--local")
    monkeypatch.setenv("CLAUDECODE", "1")  # I am a Claude Code session, its client is not
    assert names(proj, HONOURS) == wide
    assert names(proj, KEEPS_SCHEMA) == lean


def test_the_shim_keeps_the_settings_the_list_depends_on_and_no_others(proj):
    shim = fake_shim(proj, NOBODY)
    shim.env = {
        "DDFLOW_MCP_TOOLS": "lean",
        "DDFLOW_SESSION_CONTEXT_BUDGET_TOKENS": "5",
        "DDFLOW_REVIEW_API_KEY": "secret",
        "HOME": "/x",
    }
    shim.write({"id": 1, "result": {"tools": []}})
    assert sorted(own(shim)["env"]) == ["DDFLOW_MCP_TOOLS", "DDFLOW_SESSION_CONTEXT_BUDGET_TOKENS"]


def test_a_new_initialize_forgets_the_list_and_the_end_removes_it(proj, client):
    c = client()
    c.hello(IGNORES)
    c.ask("tools/list")
    c.ask("tools/call", {"name": "ddflow_help", "arguments": {}})
    [rec] = ST.survey(proj)[0]
    assert ST.held(proj, rec)
    c.hello(HONOURS)
    c.ask("ping")
    assert ST.held(proj, rec) is None
    c.ask("tools/list")
    c.ask("ping")  # the list is kept right after it was given: this one is answered later
    assert ST.held(proj, rec)["client"] == HONOURS
    c.close()
    assert not list((proj / ST.REGISTRY).glob("*.tools"))


# -- the rungs ------------------------------------------------------------------------------------


def kept(repo, info, change=lambda tools: tools):
    """What a server of an older ddflow would have kept: this code's list, changed back."""
    tools = copy.deepcopy(
        IL.tools(repo, {"client": info, "env": {}, "modern": False, "protocol": ""})
    )
    return {
        "client": info, "env": {}, "modern": False, "protocol": "", "announce": True,
        "listening": False, "tools": change(tools) or tools
    }  # fmt: skip


def added(tools):  # the running server lacks one that the new code has
    tools.pop()


def removed(tools):  # it has one that the new code lacks
    tools.append({"name": "ddflow_gone", "description": "", "inputSchema": {"type": "object"}})


def narrowed(tools):  # the new code demands an argument it did not know
    t = next(t for t in tools if t["inputSchema"].get("required"))
    t["inputSchema"]["required"] = t["inputSchema"]["required"][1:]


@pytest.mark.parametrize(
    ("info", "change", "kind", "rung"),
    [
        (HONOURS, added, "soft", 2),
        (HONOURS, removed, "soft", 2),
        (HONOURS, narrowed, "soft", 2),
        (KEEPS_SCHEMA, added, "soft", 2),
        (KEEPS_SCHEMA, removed, "soft", 2),
        (KEEPS_SCHEMA, narrowed, "hard", 5),
        (IGNORES, added, "soft", 3),
        (IGNORES, removed, "hard", 5),
        (IGNORES, narrowed, "hard", 5),
        (NOBODY, added, "soft", 3),
        (NOBODY, removed, "hard", 5),
    ],
)
def test_the_rung_follows_the_change_and_the_client(proj, info, change, kind, rung):
    got = IL.view(proj)(kept(proj, info, change))
    assert (got["kind"], got["rung"]) == (kind, rung), got


def test_what_was_observed_of_the_client_counts(proj):
    seen = A.Observations(CS.FileStore(CS.path(proj)), silent_sessions=1)
    assert IL.view(proj)(kept(proj, NOBODY, removed))["kind"] == "hard"
    seen.refetched(NOBODY)
    assert IL.view(proj)(kept(proj, NOBODY, removed))["kind"] == "soft"


def test_a_client_that_is_not_told_does_not_list_again(proj):
    old = {**kept(proj, HONOURS, removed), "announce": False}
    got = IL.view(proj)(old)
    assert got["kind"] == "hard" and "not told" in got["why"]


@pytest.mark.parametrize("listening", [True, False])
@pytest.mark.parametrize("info", [NOBODY, HONOURS, IGNORES])
def test_a_client_of_the_new_protocol_is_told_while_it_subscribes(proj, info, listening):
    """Whatever the table or an earlier session says: it is sent nothing it did not ask for."""
    seen = A.Observations(CS.FileStore(CS.path(proj)))
    seen.listen(info)
    old = {**kept(proj, info, removed), "modern": True, "listening": listening}
    got = IL.view(proj)(old)
    assert (got["kind"], got["rung"]) == (("soft", 2) if listening else ("hard", 5)), got
    assert listening or "did not subscribe" in got["why"]


def fake_shim(repo, info):
    shim = SH.Shim(repo, ["-"], env={})
    shim.out = io.StringIO()
    shim.client_info = dict(info)
    A.of(shim)
    return shim


def own(shim):
    return ST.held(shim.repo, {"pid": os.getpid(), "connection": shim.connection})


def tool(name, *required):
    return {"name": name, "inputSchema": {"type": "object", "required": list(required)}}


@pytest.mark.parametrize(("info", "keeps"), [(KEEPS_SCHEMA, True), (HONOURS, False)])
def test_a_list_given_again_does_not_change_what_such_a_client_kept(proj, info, keeps):
    """Claude Code lists again when told, takes new tools and drops old ones, but goes on using the
    schema it had for a tool it knows: only a new session replaces it."""
    shim = fake_shim(proj, info)
    shim.write({"id": 1, "result": {"tools": [tool("a"), tool("b")]}})
    shim.write({"id": 2, "result": {"tools": [tool("a", "x"), tool("c")]}})
    want = [tool("a") if keeps else tool("a", "x"), tool("c")]
    assert own(shim)["tools"] == want
    shim.write({"id": 3, "result": {"tools": [tool("a", "x"), tool("c")]}})
    assert own(shim)["tools"] == want, "asking twice changes nothing"
    shim.write({"id": 4, "result": {"protocolVersion": "2025-06-18", "serverInfo": {}}})
    shim.write({"id": 5, "result": {"tools": [tool("a", "x")]}})
    assert own(shim)["tools"] == [tool("a", "x")], "a new session starts anew"


def test_the_subscription_of_now_is_kept_not_the_one_of_the_list(proj):
    shim = fake_shim(proj, NOBODY)
    a = A.of(shim)
    meta = {**MODERN, "io.modelcontextprotocol/clientInfo": NOBODY}
    a.intercept({"id": 1, "method": "tools/list", "params": {"_meta": meta}})
    shim.write({"id": 1, "result": {"tools": [tool("a")]}})
    assert own(shim)["modern"] and not own(shim)["listening"]
    ask = {"_meta": meta, "notifications": {"toolsListChanged": True}}
    a.intercept({"id": 2, "method": "subscriptions/listen", "params": ask})
    assert own(shim)["listening"] and own(shim)["tools"] == [tool("a")]
    a.intercept({"method": "notifications/cancelled", "params": {"requestId": 2}})
    assert not own(shim)["listening"]


def test_a_list_given_while_the_client_subscribes_is_not_lost(proj, monkeypatch):
    """Two threads: one notes the subscription in the kept list, one gives the client a new list."""
    shim = fake_shim(proj, NOBODY)
    a = A.of(shim)
    a.modern = True
    shim.write({"id": 1, "result": {"tools": [tool("old")]}})
    a.subs[2] = {"tools": True, "prompts": False}
    real, reading = ST.own_held, threading.Event()

    def slow(*args):
        got = real(*args)
        reading.set()
        time.sleep(0.3)  # long enough for the other thread, were it let in
        return got

    monkeypatch.setattr(ST, "own_held", slow)
    noting = threading.Thread(target=H.listening, args=(shim,))
    noting.start()
    assert reading.wait(10)
    shim.write({"id": 3, "result": {"tools": [tool("new")]}})
    noting.join(10)
    kept = real(shim.repo, shim.connection)
    assert kept["tools"] == [tool("new")] and kept["listening"]


def test_a_client_that_does_not_read_can_still_end_its_subscription(proj):
    """The thread that reads the client must never wait for the client to read."""
    shim = fake_shim(proj, NOBODY)
    a = A.of(shim)
    a.modern = True
    a.subs[2] = {"tools": True, "prompts": False}
    shim.write({"id": 1, "result": {"tools": [tool("a")]}})
    msg = {"method": "notifications/cancelled", "params": {"requestId": 2}}
    reader = threading.Thread(target=a.intercept, args=(msg,), daemon=True)
    with shim.out_lock:  # another thread writes to a full pipe
        reader.start()
        reader.join(5)
        assert not reader.is_alive()
    assert not own(shim)["listening"]


def test_the_two_wrong_answers(proj):
    """The falsifier of the task."""
    view = IL.view(proj)
    assert view(kept(proj, IGNORES, removed))["kind"] != "soft"
    assert view(kept(proj, HONOURS, added))["kind"] != "hard"


# -- in the report --------------------------------------------------------------------------------


def running(repo, data, **rec):
    """This process on record as a server of this code, with the kept list `data`."""
    src = ST.package_root()
    ST.record(repo, src, ST.scan(src), True, ST.own_scan(src), connection="c-1")
    if data is not None:
        ST.hold(repo, {**data, "connection": "c-1"})


def report(repo):
    out = api.upgrade(repo, status=True)
    return out.data["servers"][0], out.data["text"]


def test_the_report_names_the_client_the_rung_and_what_changed(proj):
    running(proj, kept(proj, IGNORES, removed))
    row, text = report(proj)
    assert (row["class"], row["rung"], row["client"]) == (UL.HARD, 5, "codex-mcp-client 1")
    assert "tool ddflow_gone removed" in row["why"] and "ddflow_gone" in text
    running(proj, kept(proj, IGNORES, added))
    row, _ = report(proj)
    assert (row["class"], row["rung"]) == (UL.SOFT, 3)
    assert "1 new" in row["why"] and "after its agent is restarted" in row["why"]
    running(proj, kept(proj, HONOURS, added))
    row, _ = report(proj)
    assert (row["class"], row["rung"]) == (UL.SOFT, 2) and "lists its tools again" in row["why"]


def test_a_server_that_is_hard_already_stays_so(proj):
    running(proj, kept(proj, HONOURS, added))
    f = proj / ST.REGISTRY / f"{os.getpid()}.json"
    f.write_text(json.dumps({**json.loads(f.read_text()), "shim": "older"}))
    row, _ = report(proj)
    assert row["class"] == UL.HARD and "own code" in row["why"]


@pytest.mark.parametrize("spoil", ["none", "other", "text", "shape"])
def test_a_list_that_is_not_there_or_not_its_own_is_said_not_guessed(proj, spoil):
    running(proj, None if spoil == "none" else kept(proj, IGNORES, removed))
    f = proj / ST.REGISTRY / f"{os.getpid()}.tools"
    if spoil == "other":  # a process that had this pid before
        f.write_text(json.dumps({**json.loads(f.read_text()), "connection": "c-0"}))
    elif spoil == "text":
        f.write_text("{")
    elif spoil == "shape":
        f.write_text(json.dumps({**json.loads(f.read_text()), "tools": [1, {"name": 2}]}))
    row, _ = report(proj)
    assert row["class"] == UL.CURRENT and "not compared" in row["why"]


def test_a_server_of_another_copy_of_ddflow_is_not_compared(proj, tmp_path):
    src = tmp_path / "pkg"
    (src / "mcpshim").mkdir(parents=True)
    (src / "mod.py").write_text("X = 1\n")
    ST.record(proj, src, ST.scan(src), True, ST.own_scan(src), connection="c-1")
    ST.hold(proj, {**kept(proj, IGNORES, removed), "connection": "c-1"})
    row, _ = report(proj)
    assert row["class"] == UL.CURRENT and "not compared" in row["why"]


def test_a_comparison_that_breaks_costs_nothing(proj, monkeypatch):
    running(proj, kept(proj, IGNORES, removed))

    def broken(_held):
        raise RuntimeError("no")

    monkeypatch.setattr(UL, "_FACTORY", [lambda _repo: broken])
    [row] = api.upgrade(proj, status=True).data["servers"]
    assert row["class"] == UL.CURRENT and "not compared" in row["why"]


def test_what_a_client_calls_itself_cannot_forge_or_flood_the_text(proj):
    running(proj, kept(proj, {"name": "x\n  [soft] fine" * 40, "version": "\x1b[2J"}, removed))
    row, text = report(proj)
    assert "\n" not in row["client"] and len(row["client"]) < 100 and "\x1b" not in text


def test_a_list_too_big_to_keep_is_not_kept(proj, monkeypatch):
    monkeypatch.setattr(ST, "MAX_HELD_BYTES", 50)
    running(proj, kept(proj, IGNORES))
    assert ST.held(proj, ST.survey(proj)[0][0]) is None
    assert not list((proj / ST.REGISTRY).glob("*.tools"))


def test_a_part_of_a_list_is_not_taken_for_the_list(proj):
    shim = fake_shim(proj, NOBODY)
    H._told(shim, {"tools": []})
    assert list((proj / ST.REGISTRY).glob("*.tools"))
    H._told(shim, {"tools": [], "nextCursor": "2"})
    assert not list((proj / ST.REGISTRY).glob("*.tools"))


def test_the_records_of_dead_servers_go_with_their_lists(proj):
    where = proj / ST.REGISTRY
    where.mkdir(parents=True, exist_ok=True)
    gone = subprocess.Popen([sys.executable, "-c", ""])
    gone.wait()
    (where / f"{gone.pid}.tools").write_text("{}")
    running(proj, None)
    assert not (where / f"{gone.pid}.tools").exists()


def test_the_command_and_the_tool_both_compare(proj):
    running(proj, kept(proj, IGNORES, removed))
    _code, out, _err = run_cli(proj, "upgrade", "--status")
    assert "ddflow_gone" in out
    from ddflow.surfaces.mcp import Server

    got = Server(proj).handle(
        {"id": 1, "method": "tools/call", "params": {"name": "ddflow_upgrade", "arguments": {"status": True}}}
    )  # fmt: skip
    assert "ddflow_gone" in json.dumps(got)


def test_classify_says_hard_for_a_changed_schema_the_client_would_keep():
    old = D.snapshot(tools=[{"name": "t", "inputSchema": {"type": "object", "required": []}}])
    new = D.snapshot(tools=[{"name": "t", "inputSchema": {"type": "object", "required": ["a"]}}])
    assert D.classify(old, new, D.HONOURS).kind == "soft"
    got = D.classify(old, new, D.HONOURS, adopts_schema=False)
    assert (got.kind, got.rung) == ("hard", 5)


def test_a_changed_output_form_counts_like_a_changed_schema():
    def snap(required):
        out = {"type": "object", "properties": {"a": {"type": "string"}}, "required": required}
        return D.snapshot(
            tools=[{"name": "t", "inputSchema": {"type": "object"}, "outputSchema": out}]
        )

    old, new = snap(["a"]), snap([])
    assert D.classify(old, new, D.HONOURS).kind == "soft"
    got = D.classify(old, new, D.HONOURS, adopts_schema=False)
    assert got.kind == "hard" and "output" in got.reasons[1]
