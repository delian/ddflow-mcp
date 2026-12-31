"""`ddflow export enable|disable` writes the committed config of the checkout it runs in
(B-export-in-worktree-writes-primary-config), as `workflow` and `reviewers --shared` do."""

# ruff: noqa: F811 -- the fixtures are imported by name and taken as parameters

from __future__ import annotations

from conftest import run_cli
from test_workflow_worktree_target import (  # noqa: F401
    OK,
    SEED,
    _a_person,
    _data,
    _file,
    proj,
    tree,
)

from ddflow.surfaces import mcp


def _selected(root) -> list[str]:
    return _data(root).get("export", {}).get("documents", [])


def test_enable_and_disable_write_the_checkout_they_run_in(proj, tree):
    code, out, err = run_cli(tree, "export", "enable", "changelog")
    assert code == OK, out + err
    assert _file(proj).read_text("utf-8") == SEED, "the primary's file was written"
    assert "changelog" in _selected(tree)
    code, out, err = run_cli(tree, "export", "enable", "status")
    assert code == OK, out + err
    assert {"changelog", "status"} <= set(_selected(tree)), "the first enable was dropped"
    code, out, err = run_cli(tree, "export", "disable", "changelog")
    assert code == OK, out + err
    assert "changelog" not in _selected(tree) and "status" in _selected(tree)
    assert _file(proj).read_text("utf-8") == SEED


def test_an_appended_document_is_registered_where_it_was_enabled(proj, tree):
    code, out, err = run_cli(tree, "export", "enable", "changelog", "--mode", "append")
    assert code == OK, out + err
    assert _data(tree)["lease"]["append_only_globs"]
    assert _file(proj).read_text("utf-8") == SEED


def test_the_tool_writes_the_tree_the_server_is_called_from(proj, tree):
    server = mcp.Server(proj, called_from=tree)
    reply = server.handle(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "ddflow_export",
                "arguments": {"action": "enable", "doc": "changelog"},
            },
        }
    )
    assert "changelog" in _selected(tree), reply
    assert _file(proj).read_text("utf-8") == SEED
