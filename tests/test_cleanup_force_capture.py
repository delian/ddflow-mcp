"""`cleanup --force` when the tree cannot be captured or deleted whole, or stops being
removable while it is saved (CLN-force-any-worktree): the tree stays, and the call says so.
"""

# ruff: noqa: F811 -- a test names the imported `proj` fixture as its argument
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_cleanup_force import (  # noqa: F401 -- `proj` and `_a_person` are fixtures
    REFUSED,
    _a_person,
    _claimed,
    _dry,
    _finish,
    _forced,
    _row,
    _saved,
    proj,
)

from ddflow.infra.log import EventLog


def test_an_item_reopened_while_its_tree_was_saved_keeps_the_tree(proj, monkeypatch):
    from ddflow.services.cleanup import salvage as SV

    tree = _claimed(proj)
    (tree / "a.py").write_text("edited\n")
    _finish(proj)
    real = SV.save

    def save_then_reopen(root, loss, **kw):
        got = real(root, loss, **kw)
        log = EventLog(proj, "someone")
        log.append("item.reopened", "T1", {"reason": "fixture"})
        return got

    monkeypatch.setattr(SV, "save", save_then_reopen)
    out = _forced(proj)
    assert out.exit != 0 and tree.exists(), out.reason


def test_a_tree_that_could_not_be_deleted_whole_is_not_reported_removed(proj):
    tree = _claimed(proj)
    stuck = tree / "stuck"
    stuck.mkdir()
    (stuck / "f.txt").write_text("f\n")
    _finish(proj)
    stuck.chmod(0o555)
    try:
        if os.access(stuck, os.W_OK):
            pytest.skip("this user writes a mode-0555 directory")
        out = _forced(proj)
        assert out.exit == 1 and tree.exists(), out.reason
    finally:
        stuck.chmod(0o755)


def test_an_agent_does_not_force_a_tree_no_process_table_could_clear(proj, monkeypatch):
    from ddflow.adapters import procscan

    tree = _claimed(proj)
    (tree / "a.py").write_text("edited\n")
    _finish(proj)  # finished: with a process table an agent forces this by itself
    monkeypatch.setattr(procscan.SystemProcTable, "available", lambda self: False)
    monkeypatch.setattr(procscan.SystemProcTable, "snapshot", lambda self: [])
    assert _row(_dry(proj, tree))["verdict"] == "approval"
    out = _forced(proj)
    assert out.exit == REFUSED and tree.exists(), out.reason


def test_a_link_to_a_directory_inside_an_untracked_folder_is_saved_as_a_link(proj, tmp_path):
    tree = _claimed(proj)
    (tree / "notes").mkdir()
    (tree / "notes" / "n.txt").write_text("n\n")
    (tree / "notes" / "link").symlink_to(tmp_path, target_is_directory=True)
    _finish(proj)
    out = _forced(proj)
    assert out.exit == 0 and not tree.exists(), out.reason
    kept = _saved(out) / "files" / "notes" / "link"
    assert kept.is_symlink() and kept.readlink() == tmp_path


def test_a_folder_that_cannot_be_listed_keeps_the_tree(proj):
    tree = _claimed(proj)
    closed = tree / "notes" / "closed"
    closed.mkdir(parents=True)
    (closed / "n.txt").write_text("n\n")
    _finish(proj)
    closed.chmod(0)
    try:
        if os.access(closed, os.R_OK):
            pytest.skip("this user reads a mode-0 directory")
        out = _forced(proj)
        assert out.exit == 1 and tree.exists(), out.reason
    finally:
        closed.chmod(0o755)
