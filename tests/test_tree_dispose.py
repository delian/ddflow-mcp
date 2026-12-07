"""Every path that removes a worktree records it, and onboarding never removes a tree an
agent holds (B5e83fb22cb).

`merge` and the flow log `worktree.removed`; `cleanup --apply` and `onboard` removed
trees without it, so the fold kept `item.worktree` pointing at a directory that was gone.
And onboarding removed with force, outside the log lock and with no look at the leases,
so a tree an agent had just claimed -- clean, nothing ahead of the base -- was deleted.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli
from helpers import git, rpc_call, tool_json

from ddflow import api
from ddflow.core.model import fold
from ddflow.infra import worktree as W
from ddflow.infra.log import EventLog
from ddflow.infra.worktree import branch_exists
from ddflow.services import cleanup as C
from ddflow.services import onboard as ON
from ddflow.surfaces.mcp import Server

OK = 0


def _tree_of(repo: Path, item: str) -> Path:
    code, shown, err = run_cli(repo, "--json", "show", item)
    assert code == OK, err
    tree = Path(json.loads(shown)["worktree"])
    tree = tree if tree.is_absolute() else (repo / tree).resolve()
    assert tree.exists(), "the fixture produced no worktree"
    return tree


def _released_tree(repo: Path) -> Path:
    run_cli(repo, "init")
    run_cli(repo, "task", "add", "T1", "--title", "T1 fixture", "--globs", "a.py")
    code, _, err = run_cli(repo, "claim", "T1", agent="worker")
    assert code == OK, err
    tree = _tree_of(repo, "T1")
    code, _, err = run_cli(repo, "release", "T1", agent="worker")
    assert code == OK, err
    return tree


def _recorded_tree(repo: Path) -> str:
    return fold(EventLog(repo).read_all(), strict=False).items["T1"].worktree


def test_cleanup_apply_records_the_tree_it_removed(repo):
    tree = _released_tree(repo)
    api.cleanup(repo, apply=True, agent="sweeper")
    assert not tree.exists(), "fixture: cleanup should remove a released merged tree"
    assert _recorded_tree(repo) == "", "the fold still points at the removed tree"


def test_finished_lane_cleanup_removes_only_its_tree_after_the_worker_leaves(repo):
    tree = _released_tree(repo)
    assert run_cli(repo, "task", "add", "T2", "--title", "Sibling", "--globs", "b.py")[0] == OK
    assert run_cli(repo, "claim", "T2", agent="worker-2")[0] == OK
    sibling = _tree_of(repo, "T2")
    assert run_cli(repo, "claim", "T1", agent="worker")[0] == OK
    code, out, err = run_cli(repo, "cleanup", "--item", "T1", "--apply", agent="sweeper")
    assert code == 3 and "must be finished and released" in out + err
    assert tree.exists() and branch_exists(repo, "ddflow/T1")
    code, out, err = run_cli(tree, "abandon", "T1", "--reason", "fixture", agent="worker")
    assert code == OK, out + err
    assert tree.exists(), "a worker must be able to finish from its own checkout"
    code, out, err = run_cli(tree, "cleanup", "--item", "T1", "--apply", agent="worker")
    assert code == 2 and "you are standing in it" in out + err
    assert tree.exists()

    assert run_cli(repo, "cleanup", "--item", "", "--apply", agent="sweeper")[0] == 3
    assert tree.exists() and sibling.exists()
    # A repo-wide sweep would remove this clean, merged sibling once released.
    assert run_cli(repo, "release", "T2", agent="worker-2")[0] == OK
    code, out, err = run_cli(repo, "cleanup", "--item", "T1", "--apply", agent="sweeper")
    assert code == OK, out + err
    assert not tree.exists()
    assert not branch_exists(repo, "ddflow/T1")
    assert _recorded_tree(repo) == ""
    assert sibling.exists() and branch_exists(repo, "ddflow/T2")
    assert run_cli(repo, "cleanup", "--item", "T1", "--apply", agent="sweeper")[0] == 2


def test_finished_lane_cleanup_reports_merged_branch_only_removal_over_mcp(repo):
    tree = _released_tree(repo)
    assert run_cli(repo, "claim", "T1", agent="worker")[0] == OK
    assert run_cli(repo, "abandon", "T1", "--reason", "fixture", agent="worker")[0] == OK
    assert not tree.exists()

    # A worktree removal can leave the branch behind. The subsequent cleanup only
    # drops it once Git can prove that its tip is reachable from the base.
    unmerged = git(repo, "commit-tree", "HEAD^{tree}", "-p", "HEAD", "-m", "Unmerged fixture")
    git(repo, "branch", "ddflow/T1", unmerged)
    assert run_cli(repo, "cleanup", "--item", "T1", "--apply", agent="sweeper")[0] == 2
    assert branch_exists(repo, "ddflow/T1")
    git(repo, "branch", "-f", "ddflow/T1", "HEAD")
    code, out, err = run_cli(repo, "--json", "cleanup", "--item", "T1", "--apply", agent="sweeper")
    assert code == OK, out + err
    assert not branch_exists(repo, "ddflow/T1")

    git(repo, "branch", "ddflow/T1", "HEAD")
    result = rpc_call(Server(repo, "sweeper"), "ddflow_cleanup", item="T1", apply=True)
    body = json.loads(out)
    assert tool_json(result) == body
    assert body == {
        "schema": "cleanup@1",
        "item": "T1",
        "performed": ["Removed the merged local branch ddflow/T1."],
    }
    assert not branch_exists(repo, "ddflow/T1")


def test_finished_lane_cleanup_uses_the_items_recorded_base_for_branch_only_removal(repo):
    tree = _released_tree(repo)
    assert run_cli(repo, "claim", "T1", agent="worker")[0] == OK
    assert run_cli(repo, "abandon", "T1", "--reason", "fixture", agent="worker")[0] == OK
    assert not tree.exists()

    original_base = fold(EventLog(repo).read_all(), strict=False).items["T1"].base
    assert original_base == git(repo, "branch", "--show-current")
    git(repo, "branch", "integration")
    git(repo, "commit", "--allow-empty", "-m", "Only on the original base")
    git(repo, "branch", "ddflow/T1")
    assert run_cli(repo, "config", "--set", "worktree.base_ref", "integration")[0] == OK

    code, out, err = run_cli(repo, "cleanup", "--item", "T1", "--apply", agent="sweeper")
    assert code == OK, out + err
    assert not branch_exists(repo, "ddflow/T1")


def test_finished_lane_cleanup_can_drop_a_merged_branch_from_another_checkout(repo):
    tree = _released_tree(repo)
    assert run_cli(repo, "claim", "T1", agent="worker")[0] == OK
    assert run_cli(repo, "abandon", "T1", "--reason", "fixture", agent="worker")[0] == OK
    assert not tree.exists()
    git(repo, "branch", "coordinator")
    git(repo, "commit", "--allow-empty", "-m", "Only on the recorded base")
    git(repo, "branch", "ddflow/T1")
    git(repo, "switch", "coordinator")

    linked = repo.parent / "still-checked-out"
    git(repo, "worktree", "add", str(linked), "ddflow/T1")
    out = api.cleanup(repo, item="T1", apply=True, agent="sweeper")
    assert out.exit == 2
    assert linked.exists() and branch_exists(repo, "ddflow/T1")
    git(repo, "worktree", "remove", str(linked))

    out = api.cleanup(repo, item="T1", apply=True, agent="sweeper")
    assert out.exit == OK, out.reason
    assert not branch_exists(repo, "ddflow/T1")


def test_finished_lane_cleanup_keeps_a_tree_with_work_unmerged_into_its_recorded_base(repo):
    tree = _released_tree(repo)
    assert run_cli(repo, "claim", "T1", agent="worker")[0] == OK
    (tree / "a.py").write_text("answer = 42\n")
    git(tree, "add", "--", "a.py")
    git(tree, "commit", "-m", "Only on the worker's branch")
    assert run_cli(tree, "abandon", "T1", "--reason", "fixture", agent="worker")[0] == OK
    assert tree.exists()

    git(repo, "branch", "integration", "ddflow/T1")
    assert run_cli(repo, "config", "--set", "worktree.base_ref", "integration")[0] == OK

    code, out, err = run_cli(repo, "cleanup", "--item", "T1", "--apply", agent="sweeper")
    assert code == 2, out + err
    assert tree.exists() and branch_exists(repo, "ddflow/T1")


def test_finished_lane_cleanup_keeps_the_mcp_callers_worktree(repo):
    tree = _released_tree(repo)
    assert run_cli(repo, "claim", "T1", agent="worker")[0] == OK
    assert run_cli(tree, "abandon", "T1", "--reason", "fixture", agent="worker")[0] == OK
    assert tree.exists()
    result = rpc_call(
        Server(repo, "worker", called_from=tree), "ddflow_cleanup", item="T1", apply=True
    )
    assert tree.exists() and branch_exists(repo, "ddflow/T1")
    assert result["_meta"]["exit"] == 2
    assert any("you are standing in it" in block["text"] for block in result["content"])


def test_finished_lane_cleanup_refusal_matches_cli_and_mcp(repo):
    assert run_cli(repo, "init")[0] == OK
    code, out, err = run_cli(repo, "--json", "cleanup", "--item", "MISSING", "--apply")
    assert code == 3, out + err
    result = rpc_call(Server(repo, "sweeper"), "ddflow_cleanup", item="MISSING", apply=True)
    assert json.loads(out) == tool_json(result)
    assert json.loads(out)["refusal"] == {
        "reason": "Unknown item MISSING.",
        "outcome": "refused",
        "exit": 3,
    }


def test_finished_lane_cleanup_explains_an_unreadable_recorded_base(repo):
    assert run_cli(repo, "init")[0] == OK
    git(repo, "branch", "integration")
    assert run_cli(repo, "config", "--set", "worktree.base_ref", "integration")[0] == OK
    assert run_cli(repo, "task", "add", "T1", "--title", "T1 fixture", "--globs", "a.py")[0] == OK
    assert run_cli(repo, "claim", "T1", agent="worker")[0] == OK
    assert fold(EventLog(repo).read_all(), strict=False).items["T1"].base == "integration"
    assert run_cli(repo, "abandon", "T1", "--reason", "fixture", agent="worker")[0] == OK
    git(repo, "branch", "-d", "integration")
    git(repo, "branch", "ddflow/T1")

    out = api.cleanup(repo, item="T1", apply=True, agent="sweeper")
    assert out.exit == 2
    assert branch_exists(repo, "ddflow/T1")
    assert "could not verify merged state against integration" in out.reason


def test_finished_lane_cleanup_requires_confirmed_branch_removal(repo, monkeypatch):
    tree = _released_tree(repo)
    assert run_cli(repo, "claim", "T1", agent="worker")[0] == OK
    assert run_cli(tree, "abandon", "T1", "--reason", "fixture", agent="worker")[0] == OK
    assert tree.exists()
    attempts = []

    def retain_tree(_repo, _cfg, _log, worktree, **_kwargs):
        attempts.append(worktree.path)
        return C.Disposal("failed", "could not remove the fixture worktree")

    reads = iter((True, False))
    with monkeypatch.context() as patch:
        patch.setattr(C, "dispose_tree", retain_tree)
        patch.setattr(W, "branch_exists", lambda *_: next(reads))
        out = api.cleanup(repo, item="T1", apply=True, agent="sweeper")

    assert attempts == [tree]
    assert tree.exists() and branch_exists(repo, "ddflow/T1")
    assert out.exit == 2 and out.data["performed"] == []
    assert "could not remove the fixture worktree" in out.reason


def test_onboard_apply_records_the_tree_it_removed(repo):
    tree = _released_tree(repo)
    ON.apply(repo, [str(tree)])
    assert not tree.exists(), "fixture: onboard should remove a released merged tree"
    assert _recorded_tree(repo) == "", "the fold still points at the removed tree"


def test_onboard_apply_never_removes_a_tree_an_agent_holds(repo):
    run_cli(repo, "init")
    run_cli(repo, "task", "add", "T1", "--title", "T1 fixture", "--globs", "a.py")
    code, _, err = run_cli(repo, "claim", "T1", agent="worker")
    assert code == OK, err
    tree = _tree_of(repo, "T1")
    out = ON.apply(repo, [str(tree)])
    assert tree.exists(), f"onboard removed a live-leased tree: {out}"
    assert out[0]["outcome"] == "refused" and "worker" in out[0]["detail"], out


def test_onboard_apply_never_removes_a_tree_an_item_adopted(repo):
    """The harness's own working tree, bound to an item and released: no lease protects
    it, only adoption -- as `cleanup` already honours."""
    import subprocess

    run_cli(repo, "init")
    run_cli(repo, "task", "add", "T1", "--title", "T1 fixture", "--globs", "a.py")
    tree = repo.parent / "harness-tree"
    subprocess.run(
        ["git", "-C", str(repo), "worktree", "add", "-q", str(tree), "-b", "agent-work"],
        check=True,
    )
    code, out_, err = run_cli(tree, "claim", "T1", agent="worker")
    assert code == OK and "adopted" in out_, out_ + err
    assert run_cli(repo, "release", "T1", agent="worker")[0] == OK
    out = ON.apply(repo, [str(tree)])
    assert tree.exists(), f"onboard removed an adopted tree: {out}"


def test_the_removal_is_written_as_the_agent_ddflow_agent_names(repo, monkeypatch):
    tree = _released_tree(repo)
    monkeypatch.setenv("DDFLOW_AGENT", "sweeper-7")
    ON.apply(repo, [str(tree)])
    removed = [e for e in EventLog(repo).read_all() if e.kind == "worktree.removed"]
    assert removed and removed[-1].agent == "sweeper-7", removed


def test_the_removal_is_written_as_the_declared_agent(repo):
    """`--agent` (or `ddflow_identify`) reaches the removal, as it reaches every write."""
    tree = _released_tree(repo)
    api.onboard_run(repo, stage="preflight", apply=True, accept=[str(tree)], agent="declared-3")
    removed = [e for e in EventLog(repo).read_all() if e.kind == "worktree.removed"]
    assert removed and removed[-1].agent == "declared-3", removed


# -- dispose_tree: the one removal (B-uni-tree-lifecycle.3-dispose) ----------------------------

import subprocess  # noqa: E402

from ddflow.config import Config  # noqa: E402


def _item(repo: Path):
    return fold(EventLog(repo).read_all(), strict=False).items["T1"]


def _wt(repo: Path, tree: Path) -> W.Worktree:
    return W.Worktree(item="T1", path=tree, branch=_item(repo).branch, base="main")


def _removed_events(repo: Path):
    return [e for e in EventLog(repo).read_all() if e.kind == "worktree.removed"]


def _commit_in(tree: Path, name: str = "extra.txt") -> None:
    (tree / name).write_text("x")
    subprocess.run(["git", "-C", str(tree), "add", name], check=True)
    subprocess.run(["git", "-C", str(tree), "commit", "-qm", "work"], check=True)


def test_dispose_removes_a_clean_merged_tree_deletes_its_branch_and_logs_it(repo):
    tree = _released_tree(repo)
    wt = _wt(repo, tree)
    d = C.dispose_tree(repo, Config.load(repo), EventLog(repo, "t"), wt)
    assert d.removed and d.outcome == "removed" and d.had_branch and not d.branch_left, d
    assert not tree.exists() and not W.branch_exists(repo, wt.branch)
    assert [e.subject for e in _removed_events(repo)] == ["T1"]
    assert _recorded_tree(repo) == ""


def test_dispose_keeps_a_tree_a_live_lease_holds_but_not_the_callers_own(repo):
    run_cli(repo, "init")
    run_cli(repo, "task", "add", "T1", "--title", "T1 fixture", "--globs", "a.py")
    assert run_cli(repo, "claim", "T1", agent="worker")[0] == OK
    tree = _tree_of(repo, "T1")
    wt, cfg, log = _wt(repo, tree), Config.load(repo), EventLog(repo, "t")
    d = C.dispose_tree(repo, cfg, log, wt)
    assert d.outcome == "refused" and d.kind == "held" and "worker" in d.why, d
    assert tree.exists() and _removed_events(repo) == []
    # the item being merged holds its own lease: that does not count against its tree
    d = C.dispose_tree(repo, cfg, log, wt, item=_item(repo))
    assert d.removed, d
    assert not tree.exists() and [e.subject for e in _removed_events(repo)] == ["T1"]


def test_dispose_leaves_work_alone_unless_the_caller_has_proof(repo):
    tree = _released_tree(repo)
    _commit_in(tree)
    (tree / "scratch.txt").write_text("uncommitted")
    wt, cfg, log = _wt(repo, tree), Config.load(repo), EventLog(repo, "t")
    d = C.dispose_tree(repo, cfg, log, wt)
    assert d.outcome == "failed" and "refusing to remove" in d.why, d
    assert tree.exists() and _removed_events(repo) == []
    forced = C.dispose_tree(repo, cfg, log, wt, forced_by="the test says so")
    assert forced.removed, forced
    assert not tree.exists() and len(_removed_events(repo)) == 1


def test_dispose_says_when_the_branch_could_not_be_deleted(repo):
    tree = _released_tree(repo)
    _commit_in(tree)  # an unmerged commit: `branch -d` refuses after a forced removal
    d = C.dispose_tree(
        repo, Config.load(repo), EventLog(repo, "t"), _wt(repo, tree), forced_by="test"
    )
    assert d.removed and d.had_branch and d.branch_left, d
    assert not tree.exists()


def test_dispose_without_a_log_removes_and_records_nothing(repo):
    tree = _released_tree(repo)
    d = C.dispose_tree(repo, Config.load(repo), None, _wt(repo, tree))
    assert d.removed and not tree.exists() and _removed_events(repo) == []


def _bound_names(tree) -> tuple[set[str], set[str]]:
    """(names bound to the worktree module, names bound to its `remove`) in one module."""
    import ast

    modules: set[str] = set()
    funcs: set[str] = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.ImportFrom):
            mod = n.module or ""
            for a in n.names:
                if mod.endswith("infra") and a.name == "worktree":
                    modules.add(a.asname or a.name)
                elif mod.endswith("infra.worktree") and a.name == "remove":
                    funcs.add(a.asname or a.name)
        elif isinstance(n, ast.Import):
            modules |= {a.asname or a.name for a in n.names if a.name.endswith("infra.worktree")}
    return modules, funcs


def _calls_remove(tree, modules: set[str], funcs: set[str]) -> bool:
    import ast

    for n in ast.walk(tree):
        if not isinstance(n, ast.Call):
            continue
        f = n.func
        if isinstance(f, ast.Attribute) and f.attr == "remove" and ast.unparse(f.value) in modules:
            return True
        if isinstance(f, ast.Name) and f.id in funcs:
            return True
    return False


def _removal_callers(root: Path) -> list[str]:
    """The modules that CALL `infra.worktree.remove`, under whatever name they bound it:
    the module under an alias (`W`, `worktree`, ...) or the function imported by name."""
    import ast

    found = []
    for path in sorted(root.rglob("*.py")):
        if path.name == "worktree.py":
            continue
        tree = ast.parse(path.read_text())
        if _calls_remove(tree, *_bound_names(tree)):
            found.append(str(path.relative_to(root)))
    return found


def test_nothing_but_dispose_removes_a_worktree():
    """Merge, the PR flow, cleanup and onboarding all end in `cleanup.dispose_tree`; a new
    caller of `worktree.remove` would be an unguarded, unlogged fifth path."""
    root = Path(__file__).resolve().parents[1] / "ddflow"
    assert _removal_callers(root) == ["services/cleanup/dispose.py"]


def test_the_removal_scan_sees_every_way_to_call_it(tmp_path):
    (tmp_path / "a.py").write_text("from ..infra import worktree as X\nX.remove(1)\n")
    (tmp_path / "b.py").write_text("from ..infra.worktree import remove as rm\nrm(1)\n")
    (tmp_path / "c.py").write_text("from ..infra.worktree import remove\nremove(1)\n")
    (tmp_path / "d.py").write_text("import ddflow.infra.worktree as w\nw.remove(1)\n")
    (tmp_path / "e.py").write_text("from ..infra import worktree as W\nW.list_worktrees(1)\n")
    (tmp_path / "f.py").write_text("items = []\nitems.remove(1)\n")
    assert _removal_callers(tmp_path) == ["a.py", "b.py", "c.py", "d.py"]


# -- a slow removal must not hold the global append lock (B-worktree-disposal-global-event-lock) --


def test_a_stalled_removal_does_not_block_an_unrelated_append(repo, monkeypatch):
    """`git worktree remove` of a big tree takes minutes; held under the append lock it made
    every other claim exit 2 on AppendLockTimeout. Forced deterministically: the removal
    parks on an event while an unrelated append, with a short bound, must still succeed."""
    import threading

    tree = _released_tree(repo)
    wt, cfg = _wt(repo, tree), Config.load(repo)
    parked, release = threading.Event(), threading.Event()
    real_remove = W.remove

    def slow_remove(*args, **kwargs):
        parked.set()
        assert release.wait(timeout=30), "the test never released the removal"
        return real_remove(*args, **kwargs)

    monkeypatch.setattr(W, "remove", slow_remove)
    result: list = []
    t = threading.Thread(
        target=lambda: result.append(C.dispose_tree(repo, cfg, EventLog(repo, "d"), wt))
    )
    t.start()
    try:
        assert parked.wait(timeout=30), "the removal never started"
        other = EventLog(repo, "other", lock_timeout_s=3.0)
        other.append("session.note", "unrelated", {"text": "append while a removal is stalled"})
    finally:
        release.set()
        t.join(timeout=60)
    assert result and result[0].removed, result
    assert not tree.exists()


def test_a_claim_of_the_tree_being_removed_waits_for_the_removal_then_makes_a_new_tree(
    repo, monkeypatch
):
    """The lock is let go during the removal, so exclusion for THIS tree is its own reservation
    (B19d87ac436 must stay fixed): a claim of it waits in `W.create` until the removal has ended
    and then finds no tree and makes a new one; it never adopts the tree being deleted."""
    import threading

    tree = _released_tree(repo)
    wt, cfg = _wt(repo, tree), Config.load(repo)
    parked, release = threading.Event(), threading.Event()
    real_remove = W.remove

    def slow_remove(*args, **kwargs):
        parked.set()
        assert release.wait(timeout=60), "the test never released the removal"
        return real_remove(*args, **kwargs)

    monkeypatch.setattr(W, "remove", slow_remove)
    outcome: list = []
    claims: list = []
    t = threading.Thread(
        target=lambda: outcome.append(C.dispose_tree(repo, cfg, EventLog(repo, "d"), wt))
    )
    t.start()
    c = threading.Thread(target=lambda: claims.append(run_cli(repo, "claim", "T1", agent="worker")))
    try:
        assert parked.wait(timeout=30), "the removal never started"
        c.start()
        c.join(timeout=8)
        assert c.is_alive(), f"the claim did not wait for the removal of its tree: {claims}"
        # it waits on the TREE's reservation, not on the global append lock: another append
        # (the claim's own lease is already in) still goes through while the removal is stalled
        EventLog(repo, "other", lock_timeout_s=3.0).append(
            "session.note", "unrelated", {"text": "append during the stalled removal"}
        )
    finally:
        release.set()
        t.join(timeout=60)
        if c.ident is not None:  # started
            c.join(timeout=120)
    assert outcome and outcome[0].removed, outcome
    assert claims and claims[0][0] == OK, claims
    held = W.load_path(repo, _item(repo).worktree)
    assert held.exists(), "the claim was left with a deleted tree"
    assert _item(repo).lease is not None


def test_a_second_disposal_of_a_tree_under_removal_is_refused_not_queued(repo, monkeypatch):
    """Two disposers of one tree: the second sees the reservation and stops, visibly."""
    import threading

    tree = _released_tree(repo)
    wt, cfg = _wt(repo, tree), Config.load(repo)
    parked, release = threading.Event(), threading.Event()
    real_remove = W.remove

    def slow_remove(*args, **kwargs):
        parked.set()
        assert release.wait(timeout=60)
        return real_remove(*args, **kwargs)

    monkeypatch.setattr(W, "remove", slow_remove)
    first: list = []
    t = threading.Thread(
        target=lambda: first.append(C.dispose_tree(repo, cfg, EventLog(repo, "d"), wt))
    )
    t.start()
    try:
        assert parked.wait(timeout=30)
        second = C.dispose_tree(repo, cfg, EventLog(repo, "d2"), wt)
        assert second.outcome == "refused" and "already being removed" in second.why, second
    finally:
        release.set()
        t.join(timeout=60)
    assert first and first[0].removed, first


def test_a_claim_adopting_the_tree_being_removed_waits_for_the_removal(repo, monkeypatch):
    """An agent standing in a landed item's tree claims ANOTHER item: adoption would bind that
    tree, whose lease names no path yet. It waits for the removal like a claim of the tree."""
    import threading

    tree = _released_tree(repo)
    assert run_cli(repo, "task", "add", "T2", "--title", "Next", "--globs", "b.py")[0] == OK
    wt, cfg = _wt(repo, tree), Config.load(repo)
    parked, release = threading.Event(), threading.Event()
    real_remove = W.remove

    def slow_remove(*args, **kwargs):
        parked.set()
        assert release.wait(timeout=60)
        return real_remove(*args, **kwargs)

    monkeypatch.setattr(W, "remove", slow_remove)
    outcome: list = []
    claims: list = []
    t = threading.Thread(
        target=lambda: outcome.append(C.dispose_tree(repo, cfg, EventLog(repo, "d"), wt))
    )
    t.start()
    c = threading.Thread(target=lambda: claims.append(run_cli(tree, "claim", "T2", agent="worker")))
    try:
        assert parked.wait(timeout=30)
        c.start()
        c.join(timeout=8)
        assert c.is_alive(), f"the adopting claim did not wait for the removal: {claims}"
    finally:
        release.set()
        t.join(timeout=60)
        if c.ident is not None:  # started
            c.join(timeout=120)
    assert outcome and outcome[0].removed, outcome
    assert claims and claims[0][0] == OK, claims
    bound = fold(EventLog(repo).read_all(), strict=False).items["T2"].worktree
    assert W.load_path(repo, bound).exists(), "T2 was bound to the tree that was removed"


def test_a_retry_records_a_removal_whose_record_was_lost_to_a_locked_log(repo):
    """The tree is gone but `worktree.removed` never landed (the log stayed locked): the next
    disposal only records it rather than failing in git on a path that no longer exists."""
    tree = _released_tree(repo)
    wt, cfg = _wt(repo, tree), Config.load(repo)
    subprocess.run(["git", "-C", str(repo), "worktree", "remove", "--force", str(tree)], check=True)
    assert not tree.exists() and _recorded_tree(repo) != ""
    d = C.dispose_tree(repo, cfg, EventLog(repo, "d"), wt)
    assert d.removed, d
    assert _recorded_tree(repo) == "", "the fold still points at the removed tree"


def test_a_claim_that_outwaits_a_removal_could_not_run_and_holds_no_lease(repo):
    """The wait is bounded by `[worktree].removal_wait_s`: a removal that outlasts it is
    "could not run" (exit 2), and the fresh claim is undone, not left half-taken."""
    tree = _released_tree(repo)
    cfg_code, cfg_out, cfg_err = run_cli(repo, "config", "--set", "worktree.removal_wait_s", "0.5")
    assert cfg_code == OK, cfg_out + cfg_err
    with W.reserve(repo, tree, 0):  # a removal in flight
        code, out, err = run_cli(repo, "claim", "T1", agent="worker")
    assert code == 2 and "still being removed" in out + err, (code, out, err)
    assert _item(repo).lease is None, "the refused claim left a lease"
    assert tree.exists()


def test_an_item_rebound_during_the_removal_keeps_its_new_tree(repo, monkeypatch):
    """The removal runs without the log lock, so the item may be bound to ANOTHER tree meanwhile;
    recording the removal must not clear that newer binding."""
    tree = _released_tree(repo)
    wt, cfg = _wt(repo, tree), Config.load(repo)
    item = _item(repo)
    real_remove = W.remove

    def rebind_then_remove(*args, **kwargs):
        EventLog(repo, "other").append(
            "worktree.created",
            "T1",
            {"path": "elsewhere", "branch": "ddflow/T1-b", "base": "main", "base_sha": ""},
        )
        return real_remove(*args, **kwargs)

    monkeypatch.setattr(W, "remove", rebind_then_remove)
    d = C.dispose_tree(repo, cfg, EventLog(repo, "d"), wt, item=item)
    assert d.removed, d
    assert _recorded_tree(repo) == "elsewhere", "the removal erased the item's newer tree"


def test_a_retry_forgets_only_the_missing_trees_registration(repo):
    """The tree vanished by hand: its registration goes; a peer's (also missing) stays."""
    import shutil

    tree = _released_tree(repo)
    wt, cfg = _wt(repo, tree), Config.load(repo)
    assert run_cli(repo, "task", "add", "T2", "--title", "Peer", "--globs", "b.py")[0] == OK
    assert run_cli(repo, "claim", "T2", agent="peer")[0] == OK
    peer = _tree_of(repo, "T2")
    shutil.rmtree(tree)
    shutil.rmtree(peer)  # transiently missing, e.g. a dropped mount
    assert C.dispose_tree(repo, cfg, EventLog(repo, "d"), wt).removed
    listed = subprocess.run(
        ["git", "-C", str(repo), "worktree", "list", "--porcelain"], capture_output=True, text=True
    ).stdout
    assert str(tree) not in listed, "git still registers the removed tree"
    assert str(peer) in listed, "a peer's registration was dropped with it"


def test_a_locked_registration_is_not_forgotten(repo):
    """A `git worktree lock`ed tree whose directory is transiently missing keeps its registration."""
    import shutil

    tree = _released_tree(repo)
    wt, cfg = _wt(repo, tree), Config.load(repo)
    subprocess.run(["git", "-C", str(repo), "worktree", "lock", str(tree)], check=True)
    shutil.rmtree(tree)
    d = C.dispose_tree(repo, cfg, EventLog(repo, "d"), wt)
    assert d.outcome == "failed" and "locked" in d.why, d
    assert _recorded_tree(repo) != "", "a failed disposal must not clear the binding"
