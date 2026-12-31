"""A wrong worktree binding can be corrected, and merge never lands nothing (Bec8d5228c9).

home-simulator, item 34.8g: an MCP claim bound the item to its parent's harness tree.
The owner worked in its own tree; release + re-claim sent it back to the bound tree
("the item's own tree, from an earlier claim"), `merge --branch <real>` was refused
("it lands that branch ... Drop --branch"), and plain `merge` exited 0 on a branch with
ZERO commits ahead of main -- recording the item merged while its work never landed.

Decision D-sticky-binding-remedy: (A) merge refuses a branch with nothing ahead of its
target (`--allow-empty` for the rare legitimate case); (B) `update <id> --worktree PATH`
rebinds; (D) complete's tree check holds against the rebound tree.
"""

from __future__ import annotations

import contextlib
import json
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import pass_pipeline, run_cli
from helpers import git as _git
from helpers import item_of as _item
from helpers import requires_no_check

from ddflow.infra.log import EventLog
from ddflow.surfaces.mcp import Server

OK, FAIL, NOTHING, REFUSED = 0, 1, 2, 3


def _wrongly_bound(repo: Path) -> tuple[Path, Path]:
    """T1 bound (adopted) to `bridge`, an empty tree; the real work is on `real`."""
    run_cli(repo, "init")
    requires_no_check(repo)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "ddflow")
    bridge, real = repo.parent / "bridge", repo.parent / "real"
    _git(repo, "worktree", "add", "-q", str(bridge), "-b", "bridge-work")
    _git(repo, "worktree", "add", "-q", str(real), "-b", "real-work")
    run_cli(repo, "task", "add", "T1", "--title", "T1 fixture", "--globs", "a.py")
    code, out, err = run_cli(bridge, "claim", "T1", agent="impl")
    assert code == OK and _item(repo).branch == "bridge-work", out + err
    (real / "a.py").write_text("a = 1\n")
    _git(real, "add", "a.py")
    _git(real, "commit", "-qm", "the real work")
    return bridge, real


# --- (A) merge refuses to land nothing ------------------------------------------------


def test_merge_refuses_a_branch_with_nothing_ahead_of_its_target(repo):
    _wrongly_bound(repo)
    code, out, err = run_cli(repo, "merge", "T1", "--keep", agent="impl")
    assert code == REFUSED, out + err  # was 0: "merged T1", nothing landed
    assert "bridge-work" in err and "no commits" in err, err
    assert "update T1 --worktree" in err, err
    assert not _item(repo).merged_sha


def test_allow_empty_lands_it_anyway(repo):
    _wrongly_bound(repo)
    code, out, err = run_cli(repo, "merge", "T1", "--keep", "--allow-empty", agent="impl")
    assert code == OK, out + err
    assert _item(repo).merged_sha


# --- (B) update --worktree rebinds --------------------------------------------------


def test_update_worktree_rebinds_the_item_and_the_lease(repo):
    _bridge, real = _wrongly_bound(repo)
    code, out, err = run_cli(repo, "update", "T1", "--worktree", str(real), agent="impl")
    assert code == OK, out + err
    it = _item(repo)
    assert it.branch == "real-work" and "real" in it.worktree, (it.branch, it.worktree)
    assert it.adopted
    assert it.lease is not None and it.lease.branch == "real-work", it.lease
    assert it.lease.worktree == it.worktree
    code, out, err = run_cli(repo, "merge", "T1", "--keep", agent="impl")
    assert code == OK, out + err
    assert _git(repo, "show", "main:a.py") == "a = 1"


def test_a_released_item_rebinds_and_a_reclaim_keeps_the_new_tree(repo):
    _bridge, real = _wrongly_bound(repo)
    assert run_cli(repo, "release", "T1", agent="impl")[0] == OK
    assert run_cli(repo, "update", "T1", "--worktree", str(real), agent="impl")[0] == OK
    code, out, err = run_cli(real, "claim", "T1", agent="impl")
    assert code == OK, out + err
    assert _item(repo).branch == "real-work", out


def test_rebind_refuses_a_tree_bound_to_another_open_item(repo):
    _wrongly_bound(repo)
    run_cli(repo, "task", "add", "T2", "--title", "T2 fixture", "--globs", "b.py")
    other = repo.parent / "other"
    _git(repo, "worktree", "add", "-q", str(other), "-b", "other-work")
    assert run_cli(other, "claim", "T2", agent="impl2")[0] == OK
    code, out, err = run_cli(repo, "update", "T1", "--worktree", str(other), agent="impl")
    assert code == REFUSED, out + err
    assert "T2" in err, err
    assert _item(repo).branch == "bridge-work"


def test_rebind_refuses_what_is_not_a_linked_worktree(repo, tmp_path):
    _wrongly_bound(repo)
    for path in (repo, tmp_path / "nowhere"):
        code, out, err = run_cli(repo, "update", "T1", "--worktree", str(path), agent="impl")
        assert code in (FAIL, REFUSED), out + err
    assert _item(repo).branch == "bridge-work"


def test_rebind_refuses_an_item_another_agent_holds(repo):
    _bridge, real = _wrongly_bound(repo)
    code, out, err = run_cli(repo, "update", "T1", "--worktree", str(real), agent="intruder")
    assert code == REFUSED, out + err
    assert "impl" in err, err
    assert _item(repo).branch == "bridge-work"


def test_mcp_update_takes_a_worktree(repo):
    _bridge, real = _wrongly_bound(repo)
    srv = Server(repo)
    reply = srv.handle(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "ddflow_update",
                "arguments": {"id": "T1", "worktree": str(real), "as_agent": "impl"},
            },
        }
    )
    assert reply["result"]["_meta"]["exit"] == OK, reply
    assert _item(repo).branch == "real-work"


# --- (D) complete after a rebind ------------------------------------------------------


def test_complete_after_a_rebind_has_no_false_different_tree_note(repo):
    _bridge, real = _wrongly_bound(repo)
    assert run_cli(repo, "update", "T1", "--worktree", str(real), agent="impl")[0] == OK
    pass_pipeline(repo, "T1", omit=("merge",))
    code, out, err = run_cli(repo, "merge", "T1", "--keep", agent="impl")
    assert code == OK, out + err
    sha = _item(repo).merged_sha
    code, out, err = run_cli(
        repo, "--json", "complete", "T1", "--sha", sha, "--model", "claude", agent="impl"
    )
    assert code == OK, out + err
    assert "different tree" not in out + err, out + err
    json.loads(out)


def test_a_refused_field_edit_does_not_rebind_either(repo):
    """`update --worktree P --globs G` with G refused records nothing -- the rebind
    included (rubber_duck and roborev on the first cut: the rebind was written first)."""
    _bridge, real = _wrongly_bound(repo)
    run_cli(repo, "task", "add", "T2", "--title", "T2 fixture", "--globs", "b.py")
    other = repo.parent / "other"
    _git(repo, "worktree", "add", "-q", str(other), "-b", "other-work")
    assert run_cli(other, "claim", "T2", agent="impl2")[0] == OK
    code, out, err = run_cli(
        repo, "update", "T1", "--worktree", str(real), "--globs", "b.py", agent="impl"
    )
    assert code == REFUSED, out + err
    it = _item(repo)
    assert it.branch == "bridge-work" and it.lease.branch == "bridge-work", it


def test_merge_branch_on_a_bound_item_is_refused_before_the_empty_check(repo):
    """The critic's case: `--branch <real>` on an item bound to an empty tree. The empty
    check never sees it -- `_what_to_land` refuses a --branch for an item with its own
    tree first -- so the message is that refusal, not a misleading 'nothing ahead'."""
    _wrongly_bound(repo)
    code, out, err = run_cli(repo, "merge", "T1", "--branch", "real-work", agent="impl")
    assert code == REFUSED, out + err
    assert "Drop --branch" in err and "no commits" not in err, err


def test_rebind_refuses_a_detached_tree(repo):
    _bridge, real = _wrongly_bound(repo)
    _git(real, "checkout", "-q", "--detach")
    code, out, err = run_cli(repo, "update", "T1", "--worktree", str(real), agent="impl")
    assert code == REFUSED, out + err
    assert _item(repo).branch == "bridge-work"


def test_an_empty_worktree_is_refused_not_read_as_here(repo):
    """`--worktree "$WT"` with WT unset must not rebind to wherever the shell stands."""
    import os

    _bridge, real = _wrongly_bound(repo)
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1])}
    env.pop("DDFLOW_AGENT", None)
    p = subprocess.run(  # standing IN `real`: an empty path read as "here" is that tree
        [sys.executable, "-m", "ddflow", "--agent", "impl", "update", "T1", "--worktree", ""],
        cwd=real,
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert p.returncode == REFUSED, p.stdout + p.stderr
    assert _item(repo).branch == "bridge-work"


def test_rebind_is_decided_inside_the_lock_from_a_fresh_fold(repo, monkeypatch):
    """The critic's race: the caller's own lease lapses and another agent claims between
    the caller's snapshot and its write. Decided from the snapshot, the rebind read the
    lease as the caller's and re-acquired over the new holder."""
    from ddflow.api import items as I

    _bridge, real = _wrongly_bound(repo)
    real_open = I._open

    def open_then_arm(r, agent):
        # `update` takes no snapshot of its own any more (it folds once, under the lock). The
        # window the race lives in is therefore between the caller's last look at the log and
        # the lock: the intruder acts right when the lock is asked for, after anything the
        # update read beforehand (a fold taken before the lock would be stale here).
        log, cfg, who = real_open(r, agent)  # the caller's log: impl holds T1
        real_tx = log.transaction
        armed: list[bool] = []

        @contextlib.contextmanager
        def transaction():
            if not armed:
                armed.append(True)
                EventLog(repo, "impl").append(
                    "lease.released", "T1", {"holder": "impl", "reason": "lapsed"}
                )
                assert run_cli(repo, "claim", "T1", "--no-worktree", agent="intruder")[0] == OK
            with real_tx() as held:
                yield held

        log.transaction = transaction
        return log, cfg, who

    monkeypatch.setattr(I, "_open", open_then_arm)
    out = I.update(repo, "T1", I.ItemEdit(worktree=str(real)), agent="impl")
    assert out.exit == REFUSED, out
    it = _item(repo)
    assert it.lease.holder == "intruder" and it.branch == "bridge-work", it


def test_the_empty_check_judges_the_named_branch_for_a_borrowed_item(repo):
    """Review claim: for an item claimed --no-worktree, the check judged the caller's
    tree's branch, not --branch. It judges the branch that lands: `_what_to_land` builds
    the borrowed tree with the NAMED branch."""
    run_cli(repo, "init")
    requires_no_check(repo)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "ddflow")
    here = repo.parent / "here"
    _git(repo, "worktree", "add", "-q", str(here), "-b", "empty-here")  # nothing ahead
    _git(repo, "branch", "feature")
    feat = repo.parent / "feat"
    _git(repo, "worktree", "add", "-q", str(feat), "feature")
    (feat / "a.py").write_text("a = 1\n")
    _git(feat, "add", "a.py")
    _git(feat, "commit", "-qm", "work")
    run_cli(repo, "task", "add", "T1", "--title", "T1 fixture", "--globs", "a.py")
    assert run_cli(here, "claim", "T1", "--no-worktree", agent="impl")[0] == OK
    code, out, err = run_cli(here, "merge", "T1", "--branch", "feature", agent="impl")
    assert code == OK, out + err
    assert _git(repo, "show", "main:a.py") == "a = 1"
    # ...and the caller's own empty branch, named, is refused for having nothing.
    assert run_cli(repo, "task", "add", "T2", "--title", "T2 fixture", "--globs", "b.py")[0] == OK
    assert run_cli(here, "claim", "T2", "--no-worktree", agent="impl")[0] == OK
    code, out, err = run_cli(here, "merge", "T2", "--branch", "empty-here", agent="impl")
    assert code != OK, out + err


def test_the_primary_checkout_is_not_a_tree_to_rebind_to(repo):
    """Review claim: `W.current` returns the primary's branch. It returns None there."""
    _wrongly_bound(repo)
    for path in (str(repo), "."):
        out_ = run_cli(repo, "update", "T1", "--worktree", path, agent="impl")
        assert out_[0] == REFUSED, out_
    assert _item(repo).branch == "bridge-work"
