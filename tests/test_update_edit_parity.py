"""`ddflow update` and `ddflow_update` build their ItemEdit through ONE function, so a
field added to the dataclass cannot be wired into one surface and missed in the other
(DX-update-cli-api-duplicate)."""

from __future__ import annotations

import dataclasses

from ddflow import api
from ddflow.core import outcome as O
from ddflow.surfaces import cli
from ddflow.surfaces.declared.queue import item_edit

SAMPLE = {
    "title": "t",
    "body": "b",
    "append_body": "n",
    "needs": ["a"],
    "add_needs": ["b"],
    "remove_needs": ["c"],
    "allow_unknown_needs": True,
    "add_tags": ["x"],
    "remove_tags": ["y"],
    "globs": ["g/**"],
    "add_globs": ["h/**"],
    "remove_globs": ["i/**"],
    "tags": ["z"],
    "priority": 7,
    "line": "v2",
    "resources": ["gpu:1"],
    "worktree": "/w",
    "queue": True,
    "landed": "abc123",
    "landed_paths": ["lp/**"],
    "parent": "P2",
    "kind": "doc",
    "set": ["a=b"],
}


def test_every_item_edit_field_is_encoded():
    # a field folded from `--set` by `item_set` is marked ``set_only`` on the dataclass: it has
    # no flag, so `item_edit` cannot encode it (test_set_only_fields_are_folded_from_set)
    fields = {f.name for f in dataclasses.fields(api.ItemEdit) if not f.metadata.get("set_only")}
    assert fields == set(SAMPLE), "add the new ItemEdit field to item_edit and to SAMPLE"
    edit = item_edit(SAMPLE)
    defaults = api.ItemEdit()
    for f in dataclasses.fields(api.ItemEdit):
        if f.metadata.get("set_only"):
            continue
        assert getattr(edit, f.name) != getattr(defaults, f.name), f"item_edit drops {f.name}"


def test_set_only_fields_are_folded_from_set():
    """The exemption above is honest only while `--set` really carries them onto the edit."""
    from ddflow.api.record_update import item_set

    edit = api.ItemEdit(set=["needs_apply=tasks", "inherit=true"])
    assert item_set("phase", "P", edit) == ""
    assert (edit.needs_apply, edit.inherit) == ("tasks", True)
    assert {f.name for f in dataclasses.fields(api.ItemEdit) if f.metadata.get("set_only")} == {
        "needs_apply",
        "inherit",
    }


def test_cli_and_declared_paths_build_the_same_edit(monkeypatch, tmp_path):
    seen = []

    def fake(repo, item, edit, *, agent=""):
        seen.append(edit)
        return O.refused("test", "stop here")

    monkeypatch.setattr(cli.A_ITEMS, "update", fake)
    monkeypatch.setattr(
        cli, "_guard_foreign_launch", lambda: cli.OK
    )  # the cwd is tmp_path, not this lane's tree
    monkeypatch.chdir(tmp_path)
    argv = [
        "update", "T1", "--title", "t", "--body", "b", "--append-body", "n", "--needs", "a",
        "--add-needs", "b",         "--remove-needs", "c", "--allow-unknown-needs", "--add-tags", "x",
        "--remove-tags", "y", "--globs", "g/**", "--add-globs", "h/**",
        "--remove-globs", "i/**", "--tags", "z", "--priority", "7",
        "--line", "v2", "--resources", "gpu:1", "--worktree", "/w", "--queue", "--landed", "abc123",
        "--landed-paths", "lp/**", "--parent", "P2", "--kind", "doc", "--set", "a=b",
    ]  # fmt: skip
    cli.main(argv)
    assert seen, "the CLI never reached the api"
    assert seen[0] == item_edit(SAMPLE)


def test_declared_call_builds_the_same_edit(monkeypatch):
    from ddflow.surfaces.declared.queue import COMMANDS
    from ddflow.surfaces.registry import by_tool

    seen = []

    def fake(repo, item, edit, *, agent=""):
        seen.append(edit)
        return O.refused("test", "stop here")

    monkeypatch.setattr(api, "update", fake)
    by_tool(COMMANDS)["ddflow_update"].call(None, {"id": "T1", **SAMPLE}, "a")
    assert seen == [item_edit(SAMPLE)]


def test_item_edit_splits_comma_lists():
    assert item_edit({"needs": "a,b"}).needs == ["a", "b"]
