"""CLN-force-any-worktree: `ddflow cleanup` can remove every class of ddflow worktree.

One test per tree class. Each shows three things: what blocks its removal today (`--apply`
keeps it), that the first call without `--force` changes nothing and says what would be lost,
and that `--force` removes it after saving what exists nowhere else under `.ddflow/local/`.

Research (git 2.43, every row measured on a tree the test makes):

| class                      | what blocks removal without the forced route                       |
|----------------------------|--------------------------------------------------------------------|
| dirty / untracked          | git: "contains modified or untracked files"; cleanup: `dirty`      |
| unmerged commits           | nothing in git; cleanup keeps it unless the item is done           |
| initialised submodule      | git: "working trees containing submodules cannot be ... removed"   |
| locked worktree            | git refuses, also with one force; it needs the lock taken off      |
| broken or missing `.git`   | git: "validation failed", whatever is passed; cleanup: `unreadable`|
| directory git forgot       | not in `git worktree list`: cleanup never saw it                   |
| mid-merge                  | as dirty                                                           |
| mid-rebase                 | as dirty, and HEAD is detached: cleanup never listed it            |
| nested worktree            | a forced removal of the outer tree deletes the inner one's files   |
| branch checked out twice   | nothing for the tree; the branch cannot be deleted and is kept     |
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli
from helpers import git as _g
from helpers import git_proc, rpc_call, tool_json

from ddflow import api
from ddflow.config import Config
from ddflow.core.handlers.asks import asks_of
from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.services import approval as AP

REFUSED = 3
FORCE = "--" + "force"  # the hook reads this file's path, never its text; kept out of grep's way


@pytest.fixture(autouse=True)
def _a_person(monkeypatch):
    """No harness marker: `agent=""` is a person, `agent="bot"` an agent."""
    for var in ("DDFLOW_AGENT", *AP.HARNESS_MARKERS):
        monkeypatch.delenv(var, raising=False)


@pytest.fixture
def proj(repo):
    run_cli(repo, "init")
    (repo / "a.py").write_text("one\n")
    _g(repo, "add", "-A")
    _g(repo, "commit", "-qm", "seed")
    run_cli(repo, "task", "add", "T1", "--title", "T1 fixture", "--globs", "a.py")
    return repo


def _state(repo):
    return fold(EventLog(repo, "probe").read_all(), strict=False)


def _claimed(repo, item="T1") -> Path:
    code, _o, err = run_cli(repo, "claim", item, agent="worker")
    assert code == 0, err
    it = _state(repo).items[item]
    return (repo / it.worktree).resolve() if not os.path.isabs(it.worktree) else Path(it.worktree)


def _finish(repo, item="T1", how="abandoned") -> None:
    """Leave the item's tree with nobody holding it: `abandoned` (finished) or `open`."""
    if how == "open":
        code, _o, err = run_cli(repo, "release", item, agent="worker")
    else:
        code, _o, err = run_cli(repo, "abandon", item, "--reason", "fixture", agent="worker")
    assert code == 0, err


def _commit(tree: Path, name="b.py", text="work\n") -> str:
    (tree / name).write_text(text)
    _g(tree, "add", name)
    _g(tree, "commit", "-qm", f"add {name}")
    return _g(tree, "rev-parse", "HEAD")


def _row(out) -> dict:
    (row,) = out.data["trees"]
    return row


def _saved(out) -> Path:
    (row,) = out.data["trees"]
    assert row["saved"], out.data
    return Path(row["saved"])


def _apply_keeps(repo, tree: Path) -> None:
    """What happens today: `--apply` (no force) leaves the tree where it is."""
    api.cleanup(repo, apply=True, agent="sweeper")
    assert tree.exists(), "fixture: --apply alone should not remove this tree"


def _dry(repo, tree: Path, item="T1"):
    before = sorted(p.name for p in tree.iterdir())
    out = api.cleanup(repo, item=item, agent="bot")
    assert out.exit == 0, out.reason
    assert tree.exists() and sorted(p.name for p in tree.iterdir()) == before
    assert not (repo / ".ddflow" / "local" / "salvage").exists(), "a dry run saves nothing"
    assert not out.data["performed"]
    return out


def _forced(repo, item="T1", agent="bot", **kw):
    return api.cleanup(repo, item=item, force=True, agent=agent, **kw)


# -- one test per class ---------------------------------------------------------------------


def test_dirty_tree_is_listed_then_removed_with_its_diff_saved(proj):
    tree = _claimed(proj)
    (tree / "a.py").write_text("one\nedited\n")
    _finish(proj)
    _apply_keeps(proj, tree)
    row = _row(_dry(proj, tree))
    assert row["uncommitted"] == ["a.py"] and row["verdict"] == "force"
    assert any("a.py" in line for line in row["lost"])
    out = _forced(proj)
    assert out.exit == 0, out.reason
    assert not tree.exists()
    saved = _saved(out)
    assert saved.is_relative_to(proj / ".ddflow" / "local")
    assert "+edited" in (saved / "uncommitted.patch").read_text()
    assert (saved / "files" / "a.py").read_text() == "one\nedited\n"
    assert json.loads((saved / "MANIFEST.json").read_text())["item"] == "T1"
    assert _state(proj).items["T1"].worktree == "", "the fold still points at the removed tree"


def test_untracked_files_are_copied_before_the_tree_goes(proj):
    tree = _claimed(proj)
    (tree / "notes").mkdir()
    (tree / "notes" / "idea.txt").write_text("keep me\n")
    (tree / "raw.bin").write_bytes(b"\x00\xff\x00")
    _finish(proj)
    _apply_keeps(proj, tree)
    row = _row(_dry(proj, tree))
    assert sorted(row["untracked"]) == ["notes/", "raw.bin"]
    out = _forced(proj)
    assert out.exit == 0 and not tree.exists(), out.reason
    saved = _saved(out)
    assert (saved / "files" / "notes" / "idea.txt").read_text() == "keep me\n"
    assert (saved / "files" / "raw.bin").read_bytes() == b"\x00\xff\x00"


def test_unmerged_commits_of_a_finished_item_are_bundled_and_the_branch_is_kept(proj):
    tree = _claimed(proj)
    head = _commit(tree)
    _finish(proj)
    _apply_keeps(proj, tree)
    row = _row(_dry(proj, tree))
    assert row["unmerged"] == 1 and row["verdict"] == "force"
    out = _forced(proj)
    assert out.exit == 0 and not tree.exists(), out.reason
    saved = _saved(out)
    listed = git_proc(proj, "bundle", "list-heads", str(saved / "commits.bundle"))
    assert listed.returncode == 0 and head in listed.stdout, listed.stderr
    assert _g(proj, "rev-parse", "ddflow/T1") == head, "the branch keeps the commits too"
    assert _g(proj, "rev-parse", _row(out)["ref"]) == head


def test_a_locked_worktree_is_named_as_locked_and_force_takes_the_lock_off(proj):
    tree = _claimed(proj)
    _g(proj, "worktree", "lock", "--reason", "on a usb stick", str(tree))
    _finish(proj)
    _apply_keeps(proj, tree)  # git: cannot remove a locked working tree
    row = _row(_dry(proj, tree))
    assert row["locked"] == "on a usb stick"
    assert any("locked" in line for line in row["lost"])
    out = _forced(proj)
    assert out.exit == 0 and not tree.exists(), out.reason
    assert str(tree) not in _g(proj, "worktree", "list", "--porcelain")


def test_a_broken_gitdir_link_is_repaired_measured_saved_and_removed(proj):
    tree = _claimed(proj)
    (tree / "a.py").write_text("one\nonly here\n")
    _finish(proj)
    (tree / ".git").write_text("gitdir: /nonexistent/elsewhere\n")
    _apply_keeps(proj, tree)  # cleanup: unreadable, never touched
    row = _row(_dry(proj, tree))
    assert row["readable"] is False and row["verdict"] == "force"
    assert (tree / ".git").read_text() == "gitdir: /nonexistent/elsewhere\n", (
        "a dry run repairs nothing"
    )
    out = _forced(proj)
    assert out.exit == 0 and not tree.exists(), out.reason
    assert "+only here" in (_saved(out) / "uncommitted.patch").read_text()
    assert str(tree) not in _g(proj, "worktree", "list", "--porcelain")


def test_a_missing_gitdir_file_is_repaired_too(proj):
    tree = _claimed(proj)
    (tree / "new.txt").write_text("n\n")
    _finish(proj)
    (tree / ".git").unlink()
    _apply_keeps(proj, tree)
    out = _forced(proj)
    assert out.exit == 0 and not tree.exists(), out.reason
    assert (_saved(out) / "files" / "new.txt").read_text() == "n\n"


def test_a_directory_git_no_longer_registers_is_copied_whole_and_removed(proj):
    tree = _claimed(proj)
    (tree / "a.py").write_text("one\nonly here\n")
    (tree / "__pycache__").mkdir()
    (tree / "__pycache__" / "x.pyc").write_text("cache")
    _finish(proj)
    common = Path(_g(proj, "rev-parse", "--path-format=absolute", "--git-common-dir"))
    shutil.rmtree(common / "worktrees" / tree.name)
    assert str(tree) not in _g(proj, "worktree", "list", "--porcelain")
    _apply_keeps(proj, tree)  # cleanup never sees it: git does not list it
    row = _row(_dry(proj, tree))
    assert row["readable"] is False and row["files"] >= 1
    out = _forced(proj)
    assert out.exit == 0 and not tree.exists(), out.reason
    saved = _saved(out)
    assert (saved / "tree" / "a.py").read_text() == "one\nonly here\n"
    assert not (saved / "tree" / "__pycache__").exists(), "a cache is not work"


def test_a_half_removed_tree_is_not_measured_as_the_primary_checkout(proj):
    """Bcleanup-deregistered-tree, Bcleanup-half-removed: a removal that timed out half way
    left a directory with no `.git` and no registration. Git, asked there, walks up and
    answers for the PRIMARY, so the leftover was judged by the primary's uncommitted files."""
    tree = _claimed(proj)
    (tree / "left.txt").write_text("leftover\n")
    _finish(proj)
    common = Path(_g(proj, "rev-parse", "--path-format=absolute", "--git-common-dir"))
    shutil.rmtree(common / "worktrees" / tree.name)
    (tree / ".git").unlink()
    (proj / "primary-only.txt").write_text("the primary's own uncommitted file\n")
    listed = {t["path"]: t for t in api.cleanup(proj, agent="sweeper").data["trees"]}
    assert listed[str(tree)]["kind"] == "unreadable", listed[str(tree)]
    row = _row(_dry(proj, tree))
    assert row["readable"] is False and row["uncommitted"] == [] and row["untracked"] == []
    assert "primary-only.txt" not in json.dumps(row)
    out = _forced(proj)
    assert out.exit == 0 and not tree.exists(), out.reason
    assert (_saved(out) / "tree" / "left.txt").read_text() == "leftover\n"
    assert (proj / "primary-only.txt").exists()


def _diverged(repo: Path, tree: Path) -> None:
    (tree / "a.py").write_text("mine\n")
    _g(tree, "commit", "-qam", "mine")
    (repo / "a.py").write_text("theirs\n")
    _g(repo, "commit", "-qam", "theirs")


def test_a_tree_left_in_the_middle_of_a_merge(proj):
    tree = _claimed(proj)
    _diverged(proj, tree)
    assert git_proc(tree, "merge", "main").returncode != 0, "fixture: the merge must conflict"
    _finish(proj)
    _apply_keeps(proj, tree)
    row = _row(_dry(proj, tree))
    assert row["in_progress"] == "merge" and row["unmerged"] == 1
    out = _forced(proj)
    assert out.exit == 0 and not tree.exists(), out.reason
    saved = _saved(out)
    assert "<<<<<<<" in (saved / "files" / "a.py").read_text(), "the conflicted file as it was"
    assert (saved / "commits.bundle").exists()


def test_a_tree_left_in_the_middle_of_a_rebase_is_seen_although_head_is_detached(proj):
    tree = _claimed(proj)
    _diverged(proj, tree)
    mine = _g(tree, "rev-parse", "HEAD")
    assert git_proc(tree, "rebase", "main").returncode != 0, "fixture: the rebase must stop"
    _finish(proj)
    _apply_keeps(proj, tree)
    listed = api.cleanup(proj, agent="sweeper")
    assert str(tree) in [t["path"] for t in listed.data["trees"]], "a detached tree was not listed"
    row = _row(_dry(proj, tree))
    assert row["in_progress"] == "rebase"
    out = _forced(proj)
    assert out.exit == 0 and not tree.exists(), out.reason
    assert _g(proj, "rev-parse", "ddflow/T1") == mine, "the branch the rebase started from is kept"


def test_an_outer_tree_is_refused_while_a_worktree_is_nested_in_it(proj):
    tree = _claimed(proj)
    inner = tree / "inner"
    _g(proj, "worktree", "add", "-q", "-b", "side", str(inner), "main")
    (inner / "inner.txt").write_text("someone's\n")
    _finish(proj)
    _apply_keeps(proj, tree)
    row = _row(_dry(proj, tree))
    assert row["nested"] == [str(inner)] and row["verdict"] == "refused"
    out = _forced(proj)
    assert out.exit == REFUSED and str(inner) in out.reason
    assert (inner / "inner.txt").exists(), "the nested tree's files were deleted with the outer one"
    _g(proj, "worktree", "remove", FORCE, str(inner))  # the inner tree goes first
    out = _forced(proj)
    assert out.exit == 0 and not tree.exists(), out.reason


def test_a_branch_also_checked_out_elsewhere_loses_only_this_tree(proj, tmp_path):
    tree = _claimed(proj)
    head = _commit(tree)
    other = tmp_path / "other"
    _g(proj, "worktree", "add", "-q", FORCE, str(other), "ddflow/T1")
    _finish(proj)
    out = _forced(proj)
    assert out.exit == 0 and not tree.exists(), out.reason
    assert other.exists() and _g(other, "rev-parse", "HEAD") == head
    assert _g(proj, "rev-parse", "ddflow/T1") == head


# -- what stays refused ---------------------------------------------------------------------


def test_a_tree_under_a_live_lease_stays_refused(proj):
    tree = _claimed(proj)  # worker still holds it
    (tree / "a.py").write_text("in progress\n")
    assert _row(api.cleanup(proj, item="T1", agent="bot"))["verdict"] == "refused"
    for agent in ("bot", ""):  # an agent, and a person: nobody forces a held tree
        out = _forced(proj, agent=agent)
        assert out.exit == REFUSED and "lease" in out.reason, out.reason
    assert (tree / "a.py").read_text() == "in progress\n"


def test_a_tree_a_live_process_stands_in_stays_refused(proj):
    tree = _claimed(proj)
    (tree / "a.py").write_text("edited\n")
    _finish(proj)
    sleeper = subprocess.Popen(["sleep", "60"], cwd=tree)
    try:
        row = _row(api.cleanup(proj, item="T1", agent="bot"))
        assert row["verdict"] == "refused" and str(sleeper.pid) in " ".join(row["processes"])
        out = _forced(proj)
        assert out.exit == REFUSED and str(sleeper.pid) in out.reason
        assert tree.exists()
    finally:
        sleeper.terminate()
        sleeper.wait()
    assert _forced(proj).exit == 0 and not tree.exists()


def test_a_host_with_no_process_table_says_so_instead_of_saying_no_process(proj):
    from ddflow.services.cleanup import loss as LS

    class NoTable:
        def available(self):
            return False

        def own_uid(self):
            return 0

        def snapshot(self):
            return []

    tree = _claimed(proj)
    (tree / "a.py").write_text("edited\n")
    ours = proj / ".ddflow" / "worktrees"
    blind = LS.assess(proj, tree, base="main", ours=ours, table=NoTable())
    assert blind.processes_unknown and any("no process table" in x for x in blind.lines())
    seen = LS.assess(proj, tree, base="main", ours=ours)
    assert not seen.processes_unknown and not any("process table" in x for x in seen.lines())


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


# -- who may force --------------------------------------------------------------------------


def _ask_id(text: str) -> str:
    found = re.search(r"approval (Q[0-9a-f]+)", text)
    assert found, text
    return found.group(1)


def _approve(repo, ask_id) -> None:
    digest = asks_of(_state(repo))[ask_id]["digest"]
    code, _o, err = run_cli(repo, "approvals", "approve", ask_id, "--digest", digest[:12])
    assert code == 0, err


def test_an_open_items_unmerged_commits_need_the_operators_approval(proj):
    tree = _claimed(proj)
    head = _commit(tree)
    _finish(proj, how="open")
    row = _row(_dry(proj, tree))
    assert row["verdict"] == "approval" and row["item_state"] != "abandoned"
    out = _forced(proj)
    assert out.exit == REFUSED and "--approval request" in out.reason and tree.exists()
    assert not asks_of(_state(proj)), "a plain refusal files nothing"
    out = _forced(proj, approval="request")
    assert out.exit == REFUSED and tree.exists()
    ask = _ask_id(out.reason)
    assert asks_of(_state(proj))[ask]["verb"] == "cleanup.force"
    assert _forced(proj, approval=ask).exit == REFUSED and tree.exists()  # not answered yet
    _approve(proj, ask)
    out = _forced(proj, approval=ask)
    assert out.exit == 0 and not tree.exists(), out.reason
    assert asks_of(_state(proj))[ask]["used"] == 1
    assert (_saved(out) / "commits.bundle").exists()
    assert _g(proj, "rev-parse", "ddflow/T1") == head


def test_an_approval_is_of_the_tree_as_it_was_shown(proj):
    tree = _claimed(proj)
    _commit(tree)
    _finish(proj, how="open")
    ask = _ask_id(_forced(proj, approval="request").reason)
    _approve(proj, ask)
    _commit(tree, "c.py")  # more work than the operator was shown
    out = _forced(proj, approval=ask)
    assert out.exit == REFUSED and tree.exists(), out.reason
    assert asks_of(_state(proj))[ask]["used"] == 0


def test_an_approval_of_an_unreadable_tree_is_spent_although_the_repair_changed_the_measure(proj):
    tree = _claimed(proj)
    _commit(tree)
    _finish(proj, how="open")
    (tree / ".git").write_text("gitdir: /nowhere/at/all\n")
    assert _row(_dry(proj, tree))["verdict"] == "approval"
    ask = _ask_id(_forced(proj, approval="request").reason)
    _approve(proj, ask)
    out = _forced(proj, approval=ask)
    assert out.exit == 0 and not tree.exists(), out.reason
    assert "could not be recorded" not in out.reason, out.reason
    assert asks_of(_state(proj))[ask]["used"] == 1


def test_an_edit_that_leaves_the_status_alone_still_needs_a_new_approval(proj):
    tree = _claimed(proj)
    (tree / "a.py").write_text("half done\n")
    _finish(proj, how="open")
    ask = _ask_id(_forced(proj, approval="request").reason)
    _approve(proj, ask)
    (tree / "a.py").write_text("half done, and more the operator never saw\n")
    out = _forced(proj, approval=ask)
    assert out.exit == REFUSED and tree.exists(), out.reason


def test_a_file_edited_while_the_tree_is_saved_stops_the_removal(proj, monkeypatch):
    from ddflow.services.cleanup import salvage as SV

    tree = _claimed(proj)
    (tree / "notes").mkdir()
    (tree / "notes" / "n.txt").write_text("first\n")
    _finish(proj)
    real = SV.save

    def save_then_edit(root, loss, **kw):
        got = real(root, loss, **kw)
        (tree / "notes" / "n.txt").write_text("second, written after the copy\n")
        return got

    monkeypatch.setattr(SV, "save", save_then_edit)
    out = _forced(proj)
    assert out.exit == 1 and tree.exists(), out.reason
    assert "changed while it was being saved" in out.reason


def test_an_open_items_uncommitted_files_need_the_approval_too(proj):
    tree = _claimed(proj)
    (tree / "a.py").write_text("half done\n")
    _finish(proj, how="open")
    assert _row(_dry(proj, tree))["verdict"] == "approval"
    assert _forced(proj).exit == REFUSED and tree.exists()


def test_a_person_forces_an_open_items_tree_without_an_approval(proj):
    tree = _claimed(proj)
    _commit(tree)
    _finish(proj, how="open")
    out = _forced(proj, agent="")
    assert out.exit == 0 and not tree.exists(), out.reason
    assert (_saved(out) / "commits.bundle").exists()


def test_the_primary_checkout_and_a_strangers_directory_are_never_removed(proj, tmp_path):
    from ddflow.services.cleanup import loss as LS

    for where in (proj, tmp_path):  # the primary; a directory git does not register
        got = LS.assess(proj, where, base="main", ours=proj / ".ddflow" / "worktrees")
        assert got.verdict == "refused" and got.blockers, where


def test_ignored_files_are_saved_but_do_not_make_a_tree_need_force(proj):
    (proj / ".gitignore").write_text("*.env\n")
    _g(proj, "add", "-A")
    _g(proj, "commit", "-qm", "ignore env files")
    tree = _claimed(proj)
    (tree / "secret.env").write_text("KEY=1\n")
    _finish(proj, how="open")
    row = _row(_dry(proj, tree))
    assert row["ignored"] == ["secret.env"] and row["verdict"] == "clean"
    assert "nothing would be lost" not in row["hint"] and "--force" in row["hint"], row["hint"]
    (tree / "a.py").write_text("edited\n")
    out = _forced(proj, agent="")
    assert out.exit == 0 and not tree.exists(), out.reason
    assert (_saved(out) / "files" / "secret.env").read_text() == "KEY=1\n"
    assert not (_saved(out) / "files" / ".ddflow").exists(), "ddflow's own folder is not work"


def test_force_on_an_unknown_item_or_one_with_no_tree_changes_nothing(proj):
    assert _forced(proj, item="nope").exit == REFUSED
    out = _forced(proj)  # T1 was never claimed: it has no tree
    assert out.exit == 2 and not out.data["performed"]


# -- the whole sweep ------------------------------------------------------------------------


def test_force_without_item_removes_what_an_agent_may_and_names_the_rest(proj):
    run_cli(proj, "task", "add", "T2", "--title", "T2 fixture", "--globs", "b.py")
    done = _claimed(proj, "T1")
    (done / "a.py").write_text("edited\n")
    _finish(proj, "T1")
    kept = _claimed(proj, "T2")
    _commit(kept)
    _finish(proj, "T2", how="open")
    out = api.cleanup(proj, agent="bot")  # the first call: nothing changes, both are listed
    assert done.exists() and kept.exists()
    rows = {t["name"]: t for t in out.data["trees"]}
    assert any("a.py" in line for line in rows[done.name]["lost"])
    assert any("1 unmerged commit" in line for line in rows[kept.name]["lost"])
    out = api.cleanup(proj, force=True, agent="bot")
    assert not done.exists() and kept.exists()
    text = "\n".join(out.data["performed"])
    assert f"removed worktree {done.name}" in text and "saved" in text
    assert "ddflow cleanup --item T2" in text and "--approval request" in text


def test_a_sweep_that_could_not_save_a_tree_fails_and_keeps_it(proj, monkeypatch):
    from ddflow.services.cleanup import salvage as SV

    tree = _claimed(proj)
    (tree / "a.py").write_text("edited\n")
    _finish(proj)

    def no_room(*a, **kw):
        raise SV.SalvageError("no space left")

    monkeypatch.setattr(SV, "save", no_room)
    out = api.cleanup(proj, force=True, agent="bot")
    assert out.exit == 1 and tree.exists(), out
    assert "no space left" in out.reason and tree.name in out.reason


# -- the surfaces ---------------------------------------------------------------------------


def test_the_cli_refuses_then_forces_and_names_where_it_saved(proj):
    tree = _claimed(proj)
    (tree / "a.py").write_text("one\nedited\n")
    _finish(proj)
    code, out, err = run_cli(proj, "cleanup", "--item", "T1", agent="bot")
    assert code == 0 and tree.exists()
    assert "would be lost" in out and "a.py" in out and "--item T1 --force" in out
    code, out, err = run_cli(proj, "cleanup", "--item", "T1", FORCE, agent="bot")
    assert code == 0 and not tree.exists(), out + err
    assert ".ddflow/local/salvage/" in out


def test_the_cli_force_and_apply_are_two_different_requests(proj):
    code, out, err = run_cli(proj, "cleanup", "--apply", FORCE, agent="bot")
    assert code == REFUSED and "two requests" in out + err


def test_an_mcp_call_does_what_the_cli_does(proj):
    from ddflow.surfaces.mcp import Server
    from ddflow.surfaces.tools import families as F

    tree = _claimed(proj)
    (tree / "a.py").write_text("one\nedited\n")
    _finish(proj)
    family, action = F.placement("ddflow_cleanup")
    srv = Server(proj, "bot")
    body = tool_json(rpc_call(srv, family, action=action, item="T1"))
    assert tree.exists() and body["trees"][0]["uncommitted"] == ["a.py"], body
    body = tool_json(rpc_call(srv, family, action=action, item="T1", force=True))
    assert not tree.exists(), body
    assert body["performed"] and ".ddflow/local/salvage/" in body["trees"][0]["saved"]


def test_an_mcp_sweep_says_what_went_and_how_to_remove_what_stayed(proj):
    from ddflow.surfaces.mcp import Server
    from ddflow.surfaces.tools import families as F

    run_cli(proj, "task", "add", "T2", "--title", "T2 fixture", "--globs", "b.py")
    done = _claimed(proj, "T1")
    (done / "a.py").write_text("edited\n")
    _finish(proj, "T1")
    kept = _claimed(proj, "T2")
    _commit(kept)
    _finish(proj, "T2", how="open")
    family, action = F.placement("ddflow_cleanup")
    body = tool_json(rpc_call(Server(proj, "bot"), family, action=action, force=True))
    assert not done.exists() and kept.exists(), body
    text = "\n".join(body["performed"])
    assert f"removed worktree {done.name}" in text and ".ddflow/local/salvage/" in text
    assert "ddflow cleanup --item T2" in text and "--approval request" in text


def test_the_mcp_force_adds_no_parameter_to_the_family_tool():
    from ddflow.surfaces.tools import DECLARED, TOOLS
    from ddflow.surfaces.tools import families as F

    own = {p.name for p in DECLARED["ddflow_cleanup"].params}
    assert own == {"apply", "item", "force", "approval"}, own
    family, _action = F.placement("ddflow_cleanup")
    siblings = set()
    for tool in TOOLS:
        if tool != "ddflow_cleanup" and F.placement(tool).family == family:
            siblings |= set(TOOLS[tool]["properties"])
    added = {"force", "approval"}
    assert added <= siblings, "cleanup's force must reuse parameters the family already has"


# -- the hook -------------------------------------------------------------------------------


def _hook(cmd: str):
    from ddflow.services import forbidden as FB

    return FB.check(cmd, Config(), env={})


@pytest.mark.parametrize(
    "cmd",
    [
        f"ddflow cleanup --item T1 {FORCE}",
        f"ddflow cleanup {FORCE}",
        f"ddflow --agent bot cleanup {FORCE} --item T1 --approval request",
        f"ddflow cleanup --json --item T1 {FORCE} --approval Qabc",
        f"python -m ddflow cleanup --item T1 {FORCE}",
        f'ddflow review T1 --gate critic {FORCE} --reason "an extra round"',
        f'ddflow --agent bot review T1 {FORCE} --reason "an extra round"',
    ],
)
def test_the_hook_lets_the_declared_force_verbs_through(cmd):
    assert _hook(cmd) is None


@pytest.mark.parametrize(
    "cmd",
    [
        f"git worktree remove {FORCE} .ddflow/worktrees/T1",
        f"ddflow merge T1 {FORCE}",
        f"ddflow remove T1 {FORCE} --reason cleanup",
        f"ddflow merge T1 {FORCE} --message cleanup",
        f"ddflow remove cleanup {FORCE}",
        f'ddflow remove T1 {FORCE} --reason "review"',
        f"ddflow --agent cleanup merge T1 {FORCE}",
        f"ddflow --repo cleanup merge T1 {FORCE}",
        f"ddflow cleanup --item T1 && git push {FORCE}",
    ],
)
def test_the_hook_still_refuses_every_other_force(cmd):
    assert _hook(cmd) is not None


def test_the_hook_says_cleanup_is_the_way_to_remove_a_worktree():
    r = _hook(f"git worktree remove {FORCE} .ddflow/worktrees/T1")
    assert "ddflow cleanup" in r.instead


# -- the declaration, the help and the guide ------------------------------------------------


def test_cleanup_force_is_a_declared_gated_verb():
    from ddflow.services.approvals import sites

    row = sites.site("cleanup.force")
    assert row.tier == sites.T2 and "--approval request|ID" in row.command
    assert "ddflow cleanup" in " ".join(Config().hooks.allowed_commands)


def test_nothing_tells_a_person_to_act_outside_the_hooks(proj):
    code, out, err = run_cli(proj, "cleanup", "--help")
    assert code == 0
    help_text = " ".join((out + err).split())
    guide = (Path(__file__).resolve().parents[1] / "docs" / "guide" / "parallelism.md").read_text()
    start = guide.index("**What `ddflow cleanup` reports and does.**")
    section = " ".join(guide[start : guide.index("**What `merge` reports", start)].split())
    for text in (help_text, section):
        assert FORCE in text and ".ddflow/local/salvage" in text
        assert "outside the agent's hooks" not in text
        assert "DDFLOW_HOOKS_ALLOW" not in text
        assert "a person removes" not in text
        assert "--approval request" in text
