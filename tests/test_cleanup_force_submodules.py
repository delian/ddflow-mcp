"""`cleanup --force` on a tree that holds another repository: an initialised submodule, or a
repository of its own in an untracked folder (CLN-force-any-worktree). Everything such a
repository alone holds is saved before the tree goes.
"""

# ruff: noqa: F811 -- a test names the imported `proj` fixture as its argument
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from helpers import git as _g
from test_cleanup_force import (  # noqa: F401 -- `proj` and `_a_person` are fixtures
    REFUSED,
    _a_person,
    _apply_keeps,
    _claimed,
    _dry,
    _finish,
    _forced,
    _row,
    _saved,
    proj,
)


def _with_submodule(repo: Path, tmp: Path) -> None:
    sub = tmp / "sub"
    sub.mkdir()
    for args in (("init", "-q", "-b", "main"),):
        _g(sub, *args)
    (sub / "s.txt").write_text("s\n")
    _g(sub, "add", "-A")
    _g(sub, "-c", "user.email=t@example.com", "-c", "user.name=T", "commit", "-qm", "s")
    _g(repo, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(sub), "sm")
    _g(repo, "commit", "-qm", "add a submodule")


def test_a_tree_with_an_initialised_submodule_needs_force_and_its_edits_are_saved(proj, tmp_path):
    tree = _claimed(proj)
    _with_submodule(proj, tmp_path)
    _g(tree, "merge", "-q", "main")  # the tree gains the submodule, level with main
    _g(tree, "-c", "protocol.file.allow=always", "submodule", "update", "--init", "-q")
    _finish(proj)
    _apply_keeps(proj, tree)  # git: working trees containing submodules cannot be removed
    row = _row(_dry(proj, tree))
    assert row["submodules"] == ["sm"] and row["verdict"] == "force"
    (tree / "sm" / "s.txt").write_text("s\nedited in the submodule\n")
    out = _forced(proj)
    assert out.exit == 0 and not tree.exists(), out.reason
    patch = (_saved(out) / "submodules" / "sm" / "uncommitted.patch").read_text()
    assert "+edited in the submodule" in patch


def _tree_with_submodule(proj, tmp_path) -> Path:
    tree = _claimed(proj)
    _with_submodule(proj, tmp_path)
    _g(tree, "merge", "-q", "main")
    _g(tree, "-c", "protocol.file.allow=always", "submodule", "update", "--init", "-q")
    return tree


def test_an_ignored_file_and_a_local_commit_inside_a_submodule_are_saved(proj, tmp_path):
    tree = _tree_with_submodule(proj, tmp_path)
    sm = tree / "sm"
    _g(sm, "config", "user.email", "t@example.com")
    _g(sm, "config", "user.name", "T")
    (sm / ".gitignore").write_text("*.env\n")
    _g(sm, "add", "-A")
    _g(sm, "commit", "-qm", "only in this submodule")
    (sm / "secret.env").write_text("KEY=2\n")
    _finish(proj)
    out = _forced(proj)
    assert out.exit == 0 and not tree.exists(), out.reason
    kept = _saved(out) / "submodules" / "sm"
    assert (kept / "files" / "secret.env").read_text() == "KEY=2\n"
    assert (kept / "commits.bundle").exists()


def test_a_submodule_commit_on_a_branch_that_is_not_checked_out_is_bundled(proj, tmp_path):
    tree = _tree_with_submodule(proj, tmp_path)
    sm = tree / "sm"
    _g(sm, "config", "user.email", "t@example.com")
    _g(sm, "config", "user.name", "T")
    start = _g(sm, "rev-parse", "HEAD")
    _g(sm, "checkout", "-q", "-b", "side")
    (sm / "side.txt").write_text("only on side\n")
    _g(sm, "add", "-A")
    _g(sm, "commit", "-qm", "side work")
    side = _g(sm, "rev-parse", "HEAD")
    _g(sm, "checkout", "-q", "--detach", start)  # HEAD is level with the remote again
    _finish(proj)
    out = _forced(proj)
    assert out.exit == 0 and not tree.exists(), out.reason
    bundle = _saved(out) / "submodules" / "sm" / "commits.bundle"
    assert side in _g(proj, "bundle", "list-heads", str(bundle))


def test_an_open_items_submodule_work_needs_the_approval(proj, tmp_path):
    tree = _tree_with_submodule(proj, tmp_path)
    (tree / "sm" / "s.txt").write_text("s\nhalf done\n")
    _finish(proj, how="open")
    assert _row(_dry(proj, tree))["verdict"] == "approval"
    assert _forced(proj).exit == REFUSED and tree.exists()


def test_submodules_are_still_found_when_git_cannot_list_them(proj, tmp_path, monkeypatch):
    from ddflow.services.cleanup import loss as LS

    tree = _tree_with_submodule(proj, tmp_path)
    real = LS.W.git

    def git(cwd, *args, **kw):
        if args[:1] == ("ls-files",):
            return real(cwd, "ls-files", "--no-such-flag")  # git's own failure
        return real(cwd, *args, **kw)

    monkeypatch.setattr(LS.W, "git", git)
    assert LS._submodules(tree) == ["sm"]


def test_a_repository_of_its_own_in_an_untracked_folder_is_saved_with_its_history(proj):
    tree = _claimed(proj)
    inner = tree / "vendor"
    inner.mkdir()
    _g(inner, "init", "-q", "-b", "main")
    (inner / "v.txt").write_text("v\n")
    _g(inner, "add", "-A")
    _g(inner, "-c", "user.email=t@example.com", "-c", "user.name=T", "commit", "-qm", "v")
    head = _g(inner, "rev-parse", "HEAD")
    _finish(proj)
    out = _forced(proj)
    assert out.exit == 0 and not tree.exists(), out.reason
    kept = _saved(out) / "files" / "vendor"
    assert (kept / "v.txt").read_text() == "v\n"
    assert _g(kept, "rev-parse", "HEAD") == head, "the commits of the inner repository came too"


def _side_commit(sm: Path, name="side.txt") -> None:
    """A commit on a branch of the submodule that is not checked out: its HEAD, and so the
    tree's own status, stay where they were."""
    _g(sm, "config", "user.email", "t@example.com")
    _g(sm, "config", "user.name", "T")
    start = _g(sm, "rev-parse", "HEAD")
    _g(sm, "checkout", "-q", "-B", "side")
    (sm / name).write_text("only on side\n")
    _g(sm, "add", "-A")
    _g(sm, "commit", "-qm", f"side work {name}")
    _g(sm, "checkout", "-q", "--detach", start)


def test_an_open_items_submodule_side_branch_needs_the_approval(proj, tmp_path):
    tree = _tree_with_submodule(proj, tmp_path)
    _side_commit(tree / "sm")
    assert _g(tree, "status", "--porcelain") == "", "fixture: the tree's own status shows nothing"
    _finish(proj, how="open")
    row = _row(_dry(proj, tree))
    assert row["verdict"] == "approval", row
    assert any("no remote of it has" in line for line in row["lost"])
    assert _forced(proj).exit == REFUSED and tree.exists()


def test_a_submodule_ref_that_moves_after_the_approval_needs_a_new_one(proj, tmp_path):
    from test_cleanup_force import _approve, _ask_id

    tree = _tree_with_submodule(proj, tmp_path)
    _side_commit(tree / "sm")
    _finish(proj, how="open")
    ask = _ask_id(_forced(proj, approval="request").reason)
    _approve(proj, ask)
    _side_commit(tree / "sm", "more.txt")
    out = _forced(proj, approval=ask)
    assert out.exit == REFUSED and tree.exists(), out.reason


def test_a_submodule_is_still_saved_when_gitmodules_was_deleted(proj, tmp_path):
    tree = _tree_with_submodule(proj, tmp_path)
    _side_commit(tree / "sm")
    (tree / ".gitmodules").unlink()
    _finish(proj)
    row = _row(_dry(proj, tree))
    assert row["submodules"] == ["sm"], row
    out = _forced(proj)
    assert out.exit == 0 and not tree.exists(), out.reason
    assert (_saved(out) / "submodules" / "sm" / "commits.bundle").exists()
