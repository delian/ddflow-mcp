"""`cleanup --force` moves the tree: one rename of the whole directory into the salvage
folder, with git's directory for it (CLN-force-any-worktree, operator answer Q8640ad2bcd).
What cannot be moved stays where it is, and the record is written only once it has moved.
"""

# ruff: noqa: F811 -- a test names the imported `proj` fixture as its argument
from __future__ import annotations

import errno
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from conftest import run_cli
from helpers import git as _g
from test_cleanup_force import (  # noqa: F401 -- `proj` and `_a_person` are fixtures
    REFUSED,
    _a_person,
    _approve,
    _ask_id,
    _claimed,
    _commit,
    _dry,
    _finish,
    _forced,
    _moved,
    _row,
    _saved,
    _state,
    proj,
)

from ddflow.infra.log import EventLog
from ddflow.services.cleanup import force as CF
from ddflow.services.cleanup import salvage as SV


def test_a_link_to_a_directory_and_a_folder_nobody_can_list_go_with_the_tree(proj, tmp_path):
    tree = _claimed(proj)
    (tree / "notes").mkdir()
    (tree / "notes" / "link").symlink_to(tmp_path, target_is_directory=True)
    closed = tree / "notes" / "closed"
    closed.mkdir()
    (closed / "n.txt").write_text("n\n")
    _finish(proj)
    closed.chmod(0)
    moved = None
    try:
        out = _forced(proj)
        assert out.exit == 0 and not tree.exists(), out.reason
        moved = _moved(out) / "notes"
        assert (moved / "link").is_symlink() and (moved / "link").readlink() == tmp_path
    finally:
        (moved / "closed" if moved else closed).chmod(0o755)
    assert (moved / "closed" / "n.txt").read_text() == "n\n"


def test_a_folder_nobody_can_write_does_not_leave_half_a_tree(proj):
    """B9081f4d7a5: a deletion stopped at such a folder and was reported as done."""
    tree = _claimed(proj)
    stuck = tree / "stuck"
    stuck.mkdir()
    (stuck / "f.txt").write_text("f\n")
    _finish(proj)
    stuck.chmod(0o555)
    try:
        out = _forced(proj)
        assert out.exit == 0 and not tree.exists(), out.reason
        assert (_moved(out) / "stuck" / "f.txt").read_text() == "f\n"
    finally:
        for at in (stuck, _saved(out) / "tree" / "stuck"):
            if at.exists():
                at.chmod(0o755)


def test_a_tree_on_another_filesystem_is_refused_and_left_as_it_was(proj, monkeypatch):
    tree = _claimed(proj)
    (tree / "a.py").write_text("edited\n")
    _finish(proj)
    real = Path.rename

    def rename(self, target):
        if self == tree:
            raise OSError(errno.EXDEV, "Invalid cross-device link")
        return real(self, target)

    monkeypatch.setattr(Path, "rename", rename)
    out = _forced(proj)
    assert out.exit == 1 and tree.exists(), out.reason
    assert "filesystem" in out.reason and "worktree.salvage_dir" in out.reason
    assert _g(tree, "status", "--porcelain").strip() == "M a.py", "git still reads the tree"
    assert str(tree) in _g(proj, "worktree", "list", "--porcelain")
    assert _state(proj).items["T1"].worktree, "nothing was recorded as removed"
    monkeypatch.setattr(Path, "rename", real)
    assert _forced(proj).exit == 0 and not tree.exists()


def test_the_salvage_folder_is_a_knob(proj, tmp_path):
    tree = _claimed(proj)
    (tree / "a.py").write_text("edited\n")
    _finish(proj)
    elsewhere = tmp_path / "kept"
    assert run_cli(proj, "config", "--set", "worktree.salvage_dir", str(elsewhere))[0] == 0
    out = _forced(proj)
    assert out.exit == 0 and not tree.exists(), out.reason
    assert _saved(out).is_relative_to(elsewhere)
    assert (_moved(out) / "a.py").read_text() == "edited\n"


def test_an_item_reopened_before_the_move_keeps_its_tree(proj, monkeypatch):
    tree = _claimed(proj)
    (tree / "a.py").write_text("edited\n")
    _finish(proj)
    real = CF.authorise

    def authorise_then_reopen(log, *a, **kw):
        got = real(log, *a, **kw)
        EventLog(proj, "someone").append("item.reopened", "T1", {"reason": "fixture"})
        return got

    monkeypatch.setattr(CF, "authorise", authorise_then_reopen)
    out = _forced(proj)
    assert out.exit != 0 and tree.exists(), out.reason
    assert not (proj / ".ddflow" / "local" / "salvage").exists(), "nothing was moved"


def test_a_removal_whose_record_timed_out_is_recorded_by_the_next_call(proj, monkeypatch):
    """roborev job 7636, findings 2 and 3: `worktree.removed` is written only after the move,
    and a call that finds the tree already gone writes it instead of answering 'nothing'."""
    from ddflow.services.cleanup import dispose as DP

    tree = _claimed(proj)
    (tree / "a.py").write_text("edited\n")
    _finish(proj)
    real = DP.record_removed

    def locked(*a, **kw):
        raise DP.AppendLockTimeout("fixture: the log stayed locked")

    monkeypatch.setattr(DP, "record_removed", locked)
    out = _forced(proj)
    assert out.exit == 1 and not tree.exists(), out.reason
    assert ".ddflow/local/salvage/" in out.reason, "the failure names where the tree went"
    assert _state(proj).items["T1"].worktree, "fixture: the record was not written"
    monkeypatch.setattr(DP, "record_removed", real)
    again = _forced(proj)
    assert again.exit == 0, again.reason
    assert _state(proj).items["T1"].worktree == ""
    assert _forced(proj).exit == 2, "a third call has nothing left to do"


def test_the_record_is_not_written_when_the_move_failed(proj, monkeypatch):
    tree = _claimed(proj)
    (tree / "a.py").write_text("edited\n")
    _finish(proj)

    def no_room(*a, **kw):
        raise SV.SalvageError("no space left")

    monkeypatch.setattr(SV, "move", no_room)
    out = _forced(proj)
    assert out.exit == 1 and tree.exists() and "no space left" in out.reason
    assert _state(proj).items["T1"].worktree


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


def test_a_registered_tree_whose_git_entry_cannot_be_read_is_not_moved_without_it(proj):
    """roborev job 7644: "no entry found" and "entry not readable" are different answers."""
    tree = _claimed(proj)
    (tree / "a.py").write_text("edited\n")
    _finish(proj)
    common = Path(_g(proj, "rev-parse", "--path-format=absolute", "--git-common-dir"))
    pointer = common / "worktrees" / tree.name / "gitdir"
    kept = pointer.read_text()
    pointer.unlink()
    out = _forced(proj)
    assert out.exit == 1 and tree.exists(), out.reason
    assert (common / "worktrees" / tree.name / "HEAD").exists(), "git's directory stays too"
    assert not (proj / ".ddflow" / "local" / "salvage").exists() or not any(
        p.is_dir() for p in (proj / ".ddflow" / "local" / "salvage").iterdir()
    )
    pointer.write_text(kept)
    assert _forced(proj).exit == 0 and not tree.exists()


def test_a_tree_that_changed_after_the_approval_was_checked_is_not_moved(proj, monkeypatch):
    tree = _claimed(proj)
    _commit(tree)
    _finish(proj, how="open")
    ask = _ask_id(_forced(proj, approval="request").reason)
    _approve(proj, ask)
    real = CF.authorise

    def authorise_then_commit(*a, **kw):
        got = real(*a, **kw)
        _commit(tree, "late.py")  # after the approval was checked, before the move
        return got

    monkeypatch.setattr(CF, "authorise", authorise_then_commit)
    out = _forced(proj, approval=ask)
    assert out.exit == 1 and tree.exists(), out.reason
    assert "changed after it was measured" in out.reason
    from ddflow.core.handlers.asks import asks_of

    assert asks_of(_state(proj))[ask]["used"] == 0
