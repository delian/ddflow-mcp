"""`ddflow lanes pty` four ways (RS-pty-supervisor): the config file, the CLI, one action on the
existing `lanes` MCP tool, and a plain prompt (the help topic). No new tool is listed."""

from __future__ import annotations

import sys
import time

import pytest
from _cli_helpers import run_cli

from ddflow.adapters import pty as PT
from ddflow.config import Config
from ddflow.services import help as H
from ddflow.surfaces import mcp

pytestmark = pytest.mark.skipif(not PT.supported(), reason="needs POSIX ptys")

LANE = "lane-a"


def until(pred, what, timeout=20.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if got := pred():
            return got
        time.sleep(0.05)
    raise AssertionError(f"timed out waiting for {what}")


def call(repo, **args):
    reply = mcp.Server(repo, called_from=repo).handle(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
         "params": {"name": "ddflow_lanes", "arguments": {"view": "pty", "lane": LANE, **args}}}
    )  # fmt: skip
    return reply["result"]["content"][0]["text"], reply["result"].get("isError", False)


@pytest.fixture
def lane(repo, tmp_path):
    (repo / ".ddflow").mkdir(exist_ok=True)
    (repo / ".ddflow" / "config.toml").write_text(
        '[lanes]\njob_unit = "off"\n[pty_sup]\nexit_linger_s = 0.0\nidle_flush_s = 0.1\nstop_grace_s = 0.5\n'
    )
    script = tmp_path / "echo.py"
    script.write_text(
        "import sys\nprint('ready', flush=True)\nfor l in sys.stdin:\n    print('got', l.strip(), flush=True)\n"
    )
    yield f"{sys.executable} -u {script}"
    run_cli(repo, "lanes", "pty", LANE, "--kind", "stop")


def test_the_cli_starts_shows_sends_and_stops_a_lane(repo, lane):
    code, out, err = run_cli(repo, "lanes", "pty", LANE, "--cmd", lane)
    assert code == 0 and "runs under a pty supervisor" in out, out + err
    until(lambda: "ready" in run_cli(repo, "lanes", "pty", LANE)[1], "the first line")
    code, out, _ = run_cli(repo, "lanes", "pty", LANE, "--text", "hi there")
    assert code == 0 and "sent" in out
    until(lambda: "got hi there" in run_cli(repo, "lanes", "pty", LANE)[1], "the echo")
    code, out, _ = run_cli(repo, "lanes", "pty", LANE, "--kind", "stop")
    assert code == 0 and "stop requested" in out
    until(lambda: "not running" in run_cli(repo, "lanes", "pty", LANE)[1], "the end")


def test_a_lane_nobody_serves_exits_2_and_an_act_on_it_exits_3(repo):
    code, out, err = run_cli(repo, "lanes", "pty", "nobody")
    assert code == 2 and "no pty supervisor" in out + err
    code, _, err = run_cli(repo, "lanes", "pty", "nobody", "--text", "x")
    assert code == 3


def test_the_mcp_action_is_the_same_view_on_the_existing_tool(repo, lane):
    code, _, err = run_cli(repo, "lanes", "pty", LANE, "--cmd", lane)
    assert code == 0, err
    until(lambda: "ready" in call(repo)[0], "output through the MCP view")
    text, bad = call(repo, text="from mcp")
    assert not bad and "sent" in text
    until(lambda: "got from mcp" in call(repo)[0], "the echo")
    text, bad = call(repo, kind="stop")
    assert not bad and "stop requested" in text


def test_the_mcp_view_cannot_start_a_process(repo, lane):
    tool = next(
        t
        for t in mcp.Server(repo, called_from=repo).handle(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
        )["result"]["tools"]
        if t["name"] == "ddflow_lanes"
    )
    props = tool["inputSchema"]["properties"]
    assert "view=pty" in tool["description"]
    assert (
        "cmd" not in props and "attach" not in props
    )  # a person's acts at a shell, not a tool call


def test_no_new_tool_is_listed_for_it(repo):
    names = {
        t["name"]
        for t in mcp.Server(repo, called_from=repo).handle(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
        )["result"]["tools"]
    }
    assert not any("pty" in n for n in names)


def test_the_knobs_are_set_by_config_and_change_behaviour(repo, lane):
    code, _, err = run_cli(repo, "config", "pty_sup.enabled", "false")
    assert code == 0, err
    code, out, err = run_cli(repo, "lanes", "pty", LANE, "--cmd", lane)
    assert code == 1 and "enabled is false" in out + err
    assert Config.load(repo).pty_sup.enabled is False


def test_the_prompt_example_is_the_help_topic():
    text = H.render_topic("lane-pty")
    assert "lanes pty" in text and "Ask your agent" in text
