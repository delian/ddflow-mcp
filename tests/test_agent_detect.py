"""P-agent-lifecycle.detect: which agent connected, from every signal, recorded once.

FALSIFIER: a connecting claude-code client must resolve to the `claude` descriptor, an unknown
client to `generic` with the MCP-only ladder, signals that disagree must lower the confidence,
and a connection (including one that opens with `server/discover`) must leave ONE observation.
"""

from __future__ import annotations

import subprocess
from types import SimpleNamespace as NS

import pytest

from ddflow.api import surf_mcp
from ddflow.config import Config
from ddflow.services import agentdetect as AG
from ddflow.surfaces import mcp_protocol as P
from ddflow.surfaces.mcp import Server


def _h(hid, *, names=(), env=(), procs=(), session=()):
    return NS(
        id=hid,
        detect=NS(none=False, client_names=names, env=env, process_names=procs),
        env=NS(session_id=session),
    )


DS = [
    _h("claude", names=("claude-code",), env=("CLAUDECODE",), procs=("claude",)),
    _h("grok", names=("grok-shell-*",), procs=("grok",), session=("GROK_SESSION_ID",)),
    _h("hostA", names=("shared",)),
    _h("hostB", names=("Shared",)),
]


def test_client_name_maps_to_a_descriptor_with_its_version():
    d = AG.resolve(client={"name": "claude-code", "version": "2.1.3"}, descriptors=DS)
    assert (d.id, d.version, d.confidence, d.sources) == ("claude", "2.1.3", "medium", ("client",))


def test_the_live_descriptors_name_claude_code():
    assert AG.resolve(client={"name": "claude-code", "version": "1"}).id == "claude"


def test_a_glob_client_name_matches_case_blind():
    assert AG.resolve(client={"name": "GROK-shell-7"}, descriptors=DS).id == "grok"


def test_corroborating_signals_raise_the_confidence():
    d = AG.resolve(
        client={"name": "claude-code"},
        environ={"CLAUDECODE": "1"},
        processes=["node"],
        descriptors=DS,
    )
    assert (d.id, d.confidence, d.sources) == ("claude", "high", ("client", "env"))


def test_the_hook_argument_is_certain():
    d = AG.resolve(hook="grok", descriptors=DS)
    assert (d.id, d.confidence) == ("grok", "certain")
    assert AG.resolve(hook="nope", descriptors=DS).id == AG.GENERIC


def test_a_process_name_alone_is_low_and_a_session_variable_is_an_env_signal():
    assert AG.resolve(processes=["bash", "grok"], descriptors=DS).confidence == "low"
    d = AG.resolve(environ={"GROK_SESSION_ID": "s"}, descriptors=DS)
    assert (d.id, d.sources) == ("grok", ("env",))


def test_disagreeing_signals_keep_the_stronger_and_say_low():
    d = AG.resolve(client={"name": "claude-code"}, processes=["grok"], descriptors=DS)
    assert (d.id, d.confidence, d.conflict) == ("claude", "low", ("grok",))


def test_corroborating_direct_signals_stay_high_over_a_process_only_conflict():
    d = AG.resolve(
        client={"name": "claude-code"},
        environ={"CLAUDECODE": "1"},
        processes=["grok"],
        hook="claude",
        descriptors=DS,
    )
    assert (d.id, d.confidence, d.sources, d.conflict) == (
        "claude",
        "high",
        ("hook", "client", "env"),
        ("grok",),
    )


def test_a_name_two_descriptors_share_names_nobody():
    assert AG.resolve(client={"name": "shared"}, descriptors=DS).id == AG.GENERIC


def test_an_unknown_client_is_generic_with_the_mcp_only_ladder():
    d = AG.resolve(client={"name": "mystery", "version": "9"}, descriptors=DS)
    assert (d.id, d.confidence, d.known) == (AG.GENERIC, "none", False)
    assert d.ladder == ("first-call", "mcp-text", "instruction text")
    assert d.client == "mystery"


def test_ancestry_reads_comm_and_argv_names(tmp_path):
    procs = (
        (20, 10, "MainThread", b"node\0/x/bin/kilo\0run"),
        (10, 1, "zsh", b"zsh"),
    )
    for pid, ppid, comm, argv in procs:
        d = tmp_path / str(pid)
        d.mkdir()
        (d / "stat").write_text(f"{pid} ({comm}) S {ppid} 0 0\n")
        (d / "cmdline").write_bytes(argv)
    assert AG.ancestry_names(20, 6, tmp_path) == ["MainThread", "node", "kilo", "zsh", "zsh"]
    assert AG.ancestry_names(20, 1, tmp_path) == ["MainThread", "node", "kilo"]
    assert AG.ancestry_names(20, 0, tmp_path) == []
    assert AG.ancestry_names(999, 6, tmp_path) == []


@pytest.fixture
def repo(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / ".ddflow").mkdir()
    return tmp_path


def test_observation_is_recorded_once_and_bounded(repo):
    d = AG.resolve(client={"name": "claude-code", "version": "1"}, descriptors=DS)
    assert AG.observe(repo, d, max_rows=2) is True
    assert AG.observe(repo, d, max_rows=2) is False
    for n in ("a", "b"):
        AG.observe(repo, AG.resolve(client={"name": n}, descriptors=DS), max_rows=2)
    assert [r["client"] for r in AG.seen(repo)] == ["a", "b"]
    assert AG.observe(repo, d, max_rows=0) is False


def test_a_server_discover_connection_leaves_one_observation(repo, monkeypatch):
    monkeypatch.setenv("CLAUDECODE", "1")
    srv = Server(repo, agent="t")
    meta = {
        P.META_VERSION: "2026-07-28",
        "io.modelcontextprotocol/clientInfo": {"name": "claude-code", "version": "2.1"},
        P.META_CLIENT_CAPS: {},
    }
    msg = {"jsonrpc": "2.0", "id": 1, "method": "server/discover", "params": {"_meta": meta}}
    for _ in range(2):
        srv.handle(msg)
    rows = AG.seen(repo)
    assert len(rows) == 1
    assert (rows[0]["id"], rows[0]["version"], rows[0]["confidence"]) == ("claude", "2.1", "high")


def test_off_records_nothing(repo):
    (repo / ".ddflow" / "config.toml").write_text("[agents]\ndetect = false\n")
    assert surf_mcp.observe_agent(repo, {"name": "claude-code"}) is None
    assert AG.seen(repo) == []


def test_the_knobs_are_declared():
    a = Config().agents
    assert (a.detect, a.detect_max_rows, a.detect_process_depth) == (True, 200, 6)
