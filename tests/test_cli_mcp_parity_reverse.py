"""The two surfaces differ only where a difference is declared (B-cli-mcp-parity-identify-list,
Bf9b9abac5b).

The forward ratchet (`test_mcp_parity.py`) holds every CLI command to a tool. These hold the
other direction: an MCP tool with no CLI twin must be declared, with its reason, and the
`ddflow_list` kinds MCP has (`session`, `search`) must be words the shell's `list` knows.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from _cli_helpers import run_cli
from test_mcp_parity import cli_commands, cli_leaves

from ddflow.surfaces import exemptions as X
from ddflow.surfaces.mcp import TOOLS
from ddflow.surfaces.registry import CLI_COMMAND_NAMES, CLI_FLAG_COMMANDS

#: It walks every command or tool (B302dfa4c6a).
GOVERNS = ("ddflow/surfaces/declared/**", "ddflow/surfaces/tools/**")


def _has_cli_twin(tool: str) -> bool:
    stem = tool.removeprefix("ddflow_")
    for path in cli_leaves():
        joined = "_".join(path).replace("-", "_")
        if joined == stem:
            return True
    if any(c.via and c.via[0] == tool for c in X.DECLARATIONS if c.path):
        return True
    #: Served by a command GROUP's word (`workflow ...`), or by a verb-form of a command
    #: (`review triage ITEM`): named, never inferred from a shared name prefix.
    if stem in {*CLI_COMMAND_NAMES.values(), "workflow", "review_triage"}:
        return True
    if stem in CLI_FLAG_COMMANDS.values():
        return True  # a flag of a command: `companions --verify`
    return any(tool in tools for tools in X.COVERING_TOOLS.values())


def test_every_tool_without_a_cli_twin_declares_why():
    declared = {c.tool for c in X.DECLARATIONS if c.tool and not c.path and c.reason}
    bare = [t for t in sorted(TOOLS) if not _has_cli_twin(t) and t not in declared]
    assert not bare, (
        f"MCP tools with no CLI command and no declared reason: {bare}. Add the command, or "
        "a `Command(path=(), tool=..., reason=...)` in surfaces/exemptions.py."
    )


def test_the_reverse_detector_can_fail():
    assert not _has_cli_twin("ddflow_definitely_not_a_tool")
    assert cli_commands()


def test_list_session_is_the_session_list(repo):
    rc, out, err = run_cli(repo, "list", "session")
    rc2, out2, _ = run_cli(repo, "session", "list")
    assert "invalid choice" not in err
    assert (rc, out) == (rc2, out2)


def test_list_search_is_the_search_verb(repo):
    rc, _, err = run_cli(repo, "list", "search")
    assert rc == 3 and "--query" in err
    rc, out, _ = run_cli(repo, "list", "search", "--query", "zzzznomatch")
    rc2, out2, _ = run_cli(repo, "search", "zzzznomatch")
    assert (rc, out) == (rc2, out2)
    assert run_cli(repo, "list", "task", "--query", "x")[0] == 3
    assert run_cli(repo, "list", "session", "--query", "x")[0] == 3
    assert run_cli(repo, "list", "session", "--query", "")[0] == 3
    assert run_cli(repo, "list", "session", "--tag", "x")[0] == 3
    assert run_cli(repo, "list", "search", "--query", "q", "--tag", "x")[0] == 3


def test_identify_is_a_shell_verb(repo):
    rc, out, err = run_cli(repo, "identify", "--help")
    assert rc == 0 and "invalid choice" not in err
    rc, out, err = run_cli(repo, "identify", agent="w1")
    assert rc == 0 and "'w1'" in out


def test_identify_names_the_layer_that_won(repo, monkeypatch):
    monkeypatch.delenv("DDFLOW_AGENT", raising=False)
    _, out, _ = run_cli(repo, "identify")
    assert "(derived)" in out and "Not declared" in out
    _, out, _ = run_cli(repo, "identify", agent="w1")
    assert "'w1' (explicit)" in out and "Not declared" not in out
    monkeypatch.setenv("DDFLOW_AGENT", "envname")
    _, out, _ = run_cli(repo, "identify")
    assert "'envname' (env)" in out


def test_a_refused_json_list_keeps_the_list_envelope(repo):
    import json

    rc, out, _ = run_cli(repo, "--json", "list", "session", "--tag", "x")
    d = json.loads(out)
    assert rc == 3 and d["total"] == 0 and d["truncated"] is False and d["reason"]


def test_list_search_keeps_an_explicit_limit_of_zero(repo):
    """`list search --limit 0` answers as `search --limit 0` does: 0 is "the most a search
    gives" on both, as over MCP (B3b3ba22d4b), not swapped for the default page."""
    run_cli(repo, "task", "add", "T1", "--globs", "a.py", "--title", "zebrafinch")
    a = run_cli(repo, "list", "search", "--query", "zebrafinch", "--limit", "0")
    b = run_cli(repo, "search", "zebrafinch", "--limit", "0")
    assert b[0] == 0 and "T1" in b[1] and a[:2] == b[:2]
