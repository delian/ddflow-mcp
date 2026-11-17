"""Lane chains on the surfaces (AD-lane-chain-model): `next --json` and `dispatch --json` show
`chains`, and the three `[lanes]` knobs reach them four ways: the config file, `ddflow config`,
the MCP tools that already exist (`ddflow_configure` to set, `ddflow_view` action `dispatch` to read;
no tool is added), and a plain prompt (the help topic carries the example).
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from conftest import run_cli

from ddflow.config import Config
from ddflow.surfaces.mcp import Server


def _queue(repo: Path, hub: int = 0) -> None:
    """C <- B <- A (each needs the one before), an unrelated D, and ``hub`` items on one glob."""
    run_cli(repo, "init")
    run_cli(repo, "phase", "add", "P", "--title", "p")
    add = ["task", "add"]
    run_cli(repo, *add, "C", "--title", "c", "--phase", "P", "--globs", "own/c.py")
    run_cli(repo, *add, "B", "--title", "b", "--phase", "P", "--globs", "own/b.py", "--needs", "C")
    run_cli(repo, *add, "A", "--title", "a", "--phase", "P", "--globs", "own/a.py", "--needs", "B")
    run_cli(repo, *add, "D", "--title", "d", "--phase", "P", "--globs", "own/d.py")
    for n in range(hub):
        run_cli(
            repo,
            *add,
            f"H{n:02d}",
            "--title",
            "h",
            "--phase",
            "P",
            "--globs",
            f"hub/**,own/h{n}.py",
        )


def _next_chains(repo: Path) -> dict:
    code, out, err = run_cli(repo, "--json", "next")
    assert code == 0, (code, out, err)
    return json.loads(out)["chains"]


def _items(chains: dict) -> list[list[str]]:
    return [c["items"] for c in chains["chains"]]


def test_next_shows_the_chains_with_the_dependents_that_are_not_ready_yet(repo):
    _queue(repo)
    got = _next_chains(repo)
    assert _items(got) == [["C", "B", "A"], ["D"]], got
    first = got["chains"][0]
    assert first["startable"] is True and first["after"] == []
    assert first["links"][0] == {"item": "B", "after": "C", "reasons": ["needs:C"]}
    assert (got["max_items"], got["max_est_tokens"], got["chains_total"]) == (6, 0, 2)


def test_dispatch_json_carries_the_same_chains(repo):
    _queue(repo)
    code, out, err = run_cli(repo, "--json", "dispatch")
    assert code == 0, (code, out, err)
    body = json.loads(out)
    assert _items(body["chains"]) == [["C", "B", "A"], ["D"]], body["chains"]
    assert "chain c1: C > B > A" in body["text"]


def test_the_config_file_cuts_the_chain(repo):
    _queue(repo)
    cfg = repo / ".ddflow" / "config.toml"
    cfg.write_text(cfg.read_text("utf-8") + "\n[lanes]\nchain_max_items = 2\n", "utf-8")
    got = _next_chains(repo)
    # chains are ordered by their heads (depth, then priority, then id): C and D start, A waits
    assert _items(got) == [["C", "B"], ["D"], ["A"]], got
    assert got["chains"][2]["after"] == ["c1"]


def test_ddflow_config_sets_each_knob(repo):
    _queue(repo, hub=8)
    code, out, err = run_cli(repo, "config", "--set", "lanes.chain_max_items", "--local", "3")
    assert code == 0, (code, out, err)
    sizes = [len(i) for i in _items(_next_chains(repo))]
    assert max(sizes) <= 3, sizes
    code, out, err = run_cli(repo, "config", "lanes.chain_exclude_globs", '["hub/**"]', "--local")
    assert code == 0, (code, out, err)
    assert Config.load(repo).lanes.chain_exclude_globs == ["hub/**"]
    # the hub no longer chains the eight items together: the cut at 3 no longer applies to them
    singles = [i for i in _items(_next_chains(repo)) if i[0].startswith("H")]
    assert singles and all(len(i) == 1 for i in singles), singles


def test_the_row_cap_keeps_the_earliest_chains_and_says_how_many_there_are(repo):
    _queue(repo, hub=8)
    run_cli(repo, "config", "lanes.chain_max_rows", "2", "--local")
    got = _next_chains(repo)
    assert len(got["chains"]) == 2 and got["chains_total"] > 2, got
    shown = {c["id"] for c in got["chains"]}
    assert all(a in shown for c in got["chains"] for a in c["after"])


def _call(repo: Path, name: str, **arguments) -> dict:
    msg = {"name": name, "arguments": arguments}
    req = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": msg}
    return Server(repo, agent="lane").handle(req)["result"]


def test_the_mcp_tools_that_exist_set_the_knob_and_read_the_chains(repo):
    _queue(repo)
    out = _call(repo, "ddflow_configure", set="lanes.chain_max_items", value="1", local=True)
    assert not out.get("isError"), out
    got = _call(repo, "ddflow_view", action="dispatch")
    body = json.loads(got["content"][0]["text"])
    assert _items(body["chains"]) == [["C"], ["D"], ["B"], ["A"]], body["chains"]
    assert body["chains"]["max_items"] == 1


@pytest.mark.parametrize(
    "key,bad",
    [("chain_max_items", 0), ("chain_max_items", -3), ("chain_max_est_tokens", -1)],
)
def test_a_bad_value_is_refused(repo, key, bad):
    _queue(repo)
    code, out, err = run_cli(repo, "config", "--set", f"lanes.{key}", "--local", str(bad))
    assert code != 0, (out, err)


def test_the_help_topic_carries_the_prompt_example(repo):
    code, out, err = run_cli(repo, "help", "lanes")
    assert code == 0, (code, out, err)
    assert "chain_max_items" in out and "lane chain" in out.lower()
