"""Bd0832afb04: a `[worktree].local_files` copy follows a fix to the primary's file.

Seen 2026-11-26: the kilo route token went invalid and the operator switched the
primary's `.roborev.toml` to another model; every live worktree kept its claim-time copy,
so the standards gate (roborev, run from the worktree) kept failing on the dead route and
nothing said the copy differed. A copy ddflow made and nobody edited is now refreshed
when the primary's file changes (at a re-claim and before every gate run); a copy someone
edited is never overwritten, and is reported as differing.
"""

from __future__ import annotations

import sys
from pathlib import Path

from conftest import run_cli
from helpers import git_quiet as _git
from whole_suite_asked import whole_suite_asked  # noqa: F401 -- autouse, by import

from ddflow.infra import worktree as W


def _setup(repo: Path) -> None:
    run_cli(repo, "init")
    (repo / ".gitignore").write_text(".roborev.toml\n.ddflow/index.db*\n")
    (repo / ".roborev.toml").write_text("model = 'dead-route'\n")
    code, _out, err = run_cli(repo, "config", "--set", "worktree.local_files", ".roborev.toml")
    assert code == 0, err
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "setup")


def _tree(repo: Path, name: str) -> Path:
    tree = repo.parent / name
    _git(repo, "worktree", "add", "-q", "-b", name, str(tree))
    return tree


def test_an_unedited_copy_follows_the_primarys_fix(repo):
    _setup(repo)
    tree = _tree(repo, "wt-a")
    assert W.copy_local_files(repo, tree, [".roborev.toml"]) == [".roborev.toml"]
    (repo / ".roborev.toml").write_text("model = 'fixed-route'\n")

    report = W.copy_local_files_report(repo, tree, [".roborev.toml"])

    assert report[".roborev.toml"] is None
    assert (tree / ".roborev.toml").read_text() == "model = 'fixed-route'\n"


def test_an_edited_copy_is_never_overwritten_and_says_it_differs(repo):
    _setup(repo)
    tree = _tree(repo, "wt-b")
    W.copy_local_files(repo, tree, [".roborev.toml"])
    (tree / ".roborev.toml").write_text("model = 'mine'\n")
    (repo / ".roborev.toml").write_text("model = 'fixed-route'\n")

    report = W.copy_local_files_report(repo, tree, [".roborev.toml"])

    assert report[".roborev.toml"] == W.SKIP_EDITED
    assert (tree / ".roborev.toml").read_text() == "model = 'mine'\n"


def test_a_reclaim_refreshes_the_items_copy(repo):
    _setup(repo)
    run_cli(repo, "task", "add", "T1", "--title", "t", "--globs", "a.py")
    code, _out, err = run_cli(repo, "claim", "T1")
    assert code == 0, err
    tree = next(
        Path(w["worktree"]) for w in W.list_worktrees(repo) if w.get("branch", "").endswith("T1")
    )
    run_cli(repo, "release", "T1")
    (repo / ".roborev.toml").write_text("model = 'fixed-route'\n")

    code, _out, err = run_cli(repo, "claim", "T1")

    assert code == 0, err
    assert (tree / ".roborev.toml").read_text() == "model = 'fixed-route'\n"


def test_a_gate_run_in_the_worktree_reads_the_fixed_copy(repo):
    _setup(repo)
    run_cli(repo, "task", "add", "T2", "--title", "t", "--globs", "a.py")
    code, _out, err = run_cli(repo, "claim", "T2")
    assert code == 0, err
    check = f"{sys.executable} -c \"import sys; sys.exit(open('.roborev.toml').read() != 'model = ok\\n')\""
    code, _out, err = run_cli(repo, "config", "--set", "gate.unit_tests.command", check)
    assert code == 0, err
    (repo / ".roborev.toml").write_text("model = ok\n")

    code, out, err = run_cli(repo, "gate", "run", "T2", "unit_tests")

    assert code == 0, out + err


def test_a_copy_ddflow_has_no_record_of_is_reported_when_it_differs(repo):
    """Trees copied before this fix have no record: their stale copy is named, never silent."""
    _setup(repo)
    tree = _tree(repo, "wt-c")
    (tree / ".roborev.toml").write_text("model = 'dead-route'\n")  # an old, unrecorded copy
    (repo / ".roborev.toml").write_text("model = 'fixed-route'\n")

    report = W.copy_local_files_report(repo, tree, [".roborev.toml"])

    assert report[".roborev.toml"] == W.SKIP_DIFFERS
    assert (tree / ".roborev.toml").read_text() == "model = 'dead-route'\n"


def test_an_identical_hand_made_file_is_never_adopted_as_ddflows(repo):
    _setup(repo)
    tree = _tree(repo, "wt-d")
    (tree / ".roborev.toml").write_text("model = 'dead-route'\n")  # same bytes, hand-made
    W.copy_local_files_report(repo, tree, [".roborev.toml"])
    (repo / ".roborev.toml").write_text("model = 'fixed-route'\n")

    W.copy_local_files_report(repo, tree, [".roborev.toml"])

    assert (tree / ".roborev.toml").read_text() == "model = 'dead-route'\n"


def test_a_failed_refresh_keeps_the_existing_copy(repo, monkeypatch):
    from ddflow.infra import fsio

    _setup(repo)
    tree = _tree(repo, "wt-e")
    W.copy_local_files(repo, tree, [".roborev.toml"])
    (repo / ".roborev.toml").write_text("model = 'fixed-route'\n")

    def broken(*_a, **_k):
        raise PermissionError("read-only copy")

    monkeypatch.setattr(fsio, "atomic_write", broken)

    report = W.copy_local_files_report(repo, tree, [".roborev.toml"])

    assert report[".roborev.toml"] == W.SKIP_FAILED
    assert (tree / ".roborev.toml").read_text() == "model = 'dead-route'\n"


def test_a_gate_run_names_a_copy_it_could_not_refresh(repo, monkeypatch):
    from ddflow.api.gates import _execute as X
    from ddflow.config import Config
    from ddflow.infra import fsio

    _setup(repo)
    tree = _tree(repo, "wt-f")
    W.copy_local_files(repo, tree, [".roborev.toml"])
    (repo / ".roborev.toml").write_text("model = 'fixed-route'\n")

    def broken(*_a, **_k):
        raise PermissionError("read-only tree")

    monkeypatch.setattr(fsio, "atomic_write", broken)

    assert X._refresh_local_files(repo, Config.load(repo), tree) == [".roborev.toml"]
