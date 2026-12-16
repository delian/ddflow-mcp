"""Bug B556283b2cc: `ddflow hooks install --claude` run in a linked worktree (also with
`--repo <worktree>`) read and wrote the PRIMARY checkout's `.claude/settings.json`, never the
worktree's copy, so an item whose work is that tracked file could not regenerate it in its
own tree.

An agent's settings file is committed: it is written in the checkout the command runs in,
through the same resolver as every other tracked file (`infra.worktree.files_tree`)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from conftest import run_cli
from helpers import git_quiet

from ddflow.api import setup as AS
from ddflow.services import approval as AP
from ddflow.services import claudehooks as CH

OK = 0


@pytest.fixture(autouse=True)
def _a_person(monkeypatch):
    for var in ("DDFLOW_AGENT", *AP.HARNESS_MARKERS):
        monkeypatch.delenv(var, raising=False)


@pytest.fixture
def proj(repo):
    assert run_cli(repo, "init")[0] == OK
    return repo


@pytest.fixture
def tree(proj):
    path = proj.parent / "lane"
    git_quiet(proj, "worktree", "add", "-q", "-b", "lane", str(path))
    return path


def _settings(root: Path) -> Path:
    return CH.settings_path(root)


def _has_hook(root: Path) -> bool:
    path = _settings(root)
    return path.is_file() and "ddflow" in json.dumps(json.loads(path.read_text("utf-8")))


def test_install_in_a_linked_worktree_writes_that_worktrees_settings(proj, tree):
    code, out, err = run_cli(tree, "hooks", "install", "--claude")
    assert code == OK, out + err
    assert _has_hook(tree), "the worktree's settings file was not written"
    assert not _settings(proj).exists(), "the primary's settings file was written"
    assert str(_settings(tree).resolve()) in out + err, f"the file written is not named: {out!r}"


def test_uninstall_in_a_linked_worktree_edits_that_worktrees_settings(proj, tree):
    assert run_cli(proj, "hooks", "install", "--claude")[0] == OK
    assert run_cli(tree, "hooks", "install", "--claude")[0] == OK
    code, out, err = run_cli(tree, "hooks", "uninstall", "--claude")
    assert code == OK, out + err
    assert not _has_hook(tree)
    assert _has_hook(proj), "the primary's hook was removed from a worktree"


def test_install_in_the_primary_still_writes_the_primary(proj, tree):
    code, out, err = run_cli(proj, "hooks", "install", "--claude")
    assert code == OK, out + err
    assert _has_hook(proj)
    assert not _settings(tree).exists()


def test_the_api_writes_the_callers_checkout_and_reports_its_state(proj, tree):
    out = AS.hooks(proj, action="install", claude=True, where=tree)
    assert out.exit == OK, out.reason
    assert out.data["session_hook"] is True
    assert _has_hook(tree) and not _settings(proj).exists()
    # No caller location (a bare in-process call): the repository it was given.
    out = AS.hooks(proj, action="install", claude=True)
    assert out.exit == OK and _has_hook(proj)


def test_a_location_outside_the_repository_is_not_a_tree_of_it(proj, tmp_path):
    out = AS.hooks(proj, action="install", claude=True, where=tmp_path)
    assert out.exit == OK, out.reason
    assert _has_hook(proj)
    assert not (tmp_path / ".claude").exists()


def test_a_worktree_install_writes_what_the_primary_install_writes(proj, tree):
    """The hook lines come from the config in force on this machine (the tree's committed
    layer under the primary's machine-local one), so the two checkouts' files do not differ
    by where the installer stood."""
    local = proj / ".ddflow" / "local"
    local.mkdir(parents=True, exist_ok=True)
    (local / "config.toml").write_text('[locks]\nwrite_tools = ["MyOwnWriter"]\n', "utf-8")
    assert AS.hooks(proj, action="install", claude=True).exit == OK
    assert AS.hooks(proj, action="install", claude=True, where=tree).exit == OK
    assert "MyOwnWriter" in _settings(proj).read_text("utf-8")
    assert _settings(tree).read_text("utf-8") == _settings(proj).read_text("utf-8")
