"""`cleanup --force` on a tree that holds another repository: an initialised submodule, or a
repository of its own in an untracked folder (CLN-force-any-worktree). The tree is moved
whole, with git's directory for it, so whatever such a repository alone holds comes along
without anyone having to list it.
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


def _with_submodule(repo: Path, tmp: Path) -> None:
    sub = tmp / "sub"
    sub.mkdir()
    _g(sub, "init", "-q", "-b", "main")
    (sub / "s.txt").write_text("s\n")
    _g(sub, "add", "-A")
    _g(sub, "-c", "user.email=t@example.com", "-c", "user.name=T", "commit", "-qm", "s")
    _g(repo, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(sub), "sm")
    _g(repo, "commit", "-qm", "add a submodule")


def _tree_with_submodule(proj, tmp_path) -> Path:
    tree = _claimed(proj)
    _with_submodule(proj, tmp_path)
    _g(tree, "merge", "-q", "main")  # the tree gains the submodule, level with main
    _g(tree, "-c", "protocol.file.allow=always", "submodule", "update", "--init", "-q")
    return tree


def _side_commit(sm: Path, name="side.txt") -> str:
    """A commit on a branch of the submodule that is not checked out: its HEAD, and so the
    tree's own status, stay where they were."""
    _g(sm, "config", "user.email", "t@example.com")
    _g(sm, "config", "user.name", "T")
    start = _g(sm, "rev-parse", "HEAD")
    _g(sm, "checkout", "-q", "-B", "side")
    (sm / name).write_text("only on side\n")
    _g(sm, "add", "-A")
    _g(sm, "commit", "-qm", f"side work {name}")
    side = _g(sm, "rev-parse", "HEAD")
    _g(sm, "checkout", "-q", "--detach", start)
    return side


def _submodule_repo(out) -> Path:
    """The submodule's own repository inside the salvage folder: git keeps it under the
    worktree's directory, which is moved with the tree."""
    return _saved(out) / "gitdir" / "modules" / "sm"


def _side_ref(out) -> str:
    """The submodule's `side` branch as its moved repository records it (read as a file: the
    repository's own link back to its checkout is not rewritten by the move)."""
    return (_submodule_repo(out) / "refs" / "heads" / "side").read_text().strip()


def test_a_tree_with_an_initialised_submodule_needs_force_and_goes_whole(proj, tmp_path):
    tree = _tree_with_submodule(proj, tmp_path)
    _finish(proj)
    api_keeps = _row(_dry(proj, tree))
    assert api_keeps["submodules"] == ["sm"] and api_keeps["verdict"] == "force"
    (tree / "sm" / "s.txt").write_text("s\nedited in the submodule\n")
    (tree / "sm" / "ignored.env").write_text("KEY=2\n")
    out = _forced(proj)
    assert out.exit == 0 and not tree.exists(), out.reason
    assert (_moved(out) / "sm" / "s.txt").read_text() == "s\nedited in the submodule\n"
    assert (_moved(out) / "sm" / "ignored.env").read_text() == "KEY=2\n"
    assert (_submodule_repo(out) / "HEAD").exists()


def test_a_submodule_commit_on_a_branch_that_is_not_checked_out_is_kept(proj, tmp_path):
    tree = _tree_with_submodule(proj, tmp_path)
    side = _side_commit(tree / "sm")
    assert _g(tree, "status", "--porcelain") == "", "fixture: the tree's own status shows nothing"
    _finish(proj)
    out = _forced(proj)
    assert out.exit == 0 and not tree.exists(), out.reason
    assert _side_ref(out) == side


def test_a_submodule_whose_own_git_link_is_missing_loses_nothing(proj, tmp_path):
    """roborev job 7636, finding 1: no measurement lists this submodule, and none has to."""
    tree = _tree_with_submodule(proj, tmp_path)
    side = _side_commit(tree / "sm")
    (tree / "sm" / ".git").unlink()
    _finish(proj)
    out = _forced(proj)
    assert out.exit == 0 and not tree.exists(), out.reason
    assert _side_ref(out) == side
    assert (_moved(out) / "sm" / "s.txt").exists()


def test_a_submodule_is_kept_when_gitmodules_was_deleted(proj, tmp_path):
    tree = _tree_with_submodule(proj, tmp_path)
    side = _side_commit(tree / "sm")
    (tree / ".gitmodules").unlink()
    _finish(proj)
    out = _forced(proj)
    assert out.exit == 0 and not tree.exists(), out.reason
    assert _side_ref(out) == side


def test_an_open_items_tree_with_submodule_work_needs_the_approval(proj, tmp_path):
    tree = _tree_with_submodule(proj, tmp_path)
    _side_commit(tree / "sm")
    _finish(proj, how="open")
    assert _row(_dry(proj, tree))["verdict"] == "approval"
    assert _forced(proj).exit == REFUSED and tree.exists()


def test_a_repository_of_its_own_in_an_untracked_folder_goes_with_its_history(proj):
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
    assert _g(_moved(out) / "vendor", "rev-parse", "HEAD") == head
