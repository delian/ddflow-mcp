"""No git subprocess runs while the events lock is held (Block-git-under-events-lock): every
other command waits for that lock, so a `git status` over a big tree made under it stalls
the whole queue. The doors are driven in process and every `git` started is recorded with
whether this thread held the lock."""

from __future__ import annotations

import contextlib
import os
import subprocess
import sys
import threading
import traceback
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli

from ddflow.api.items._add import phase_close
from ddflow.api.items._edit import ItemEdit, update
from ddflow.api.knowledge import bug_tasks as BT
from ddflow.api.knowledge.bugs import bug_found
from ddflow.api.lifecycle.claim import claim
from ddflow.config import Config
from ddflow.core.model import fold
from ddflow.infra.log import EventLog, bare_agent_id
from ddflow.infra.log._lock import _HELD
from ddflow.services import eventcommit as EC
from ddflow.services import landed as LD
from ddflow.services import phase_close as PC
from ddflow.services.leases import claim as LC

A = "agent-a"


def _held() -> bool:
    me = (os.getpid(), threading.get_ident())
    return any(key[:2] == me and depth > 0 for key, depth in list(_HELD.items()))


@pytest.fixture
def under_lock(monkeypatch):
    """The git commands started while this thread held the events lock."""
    seen: list[str] = []
    real = subprocess.Popen.__init__

    def init(self, args, *a, **k):
        argv = args if isinstance(args, (list, tuple)) else [args]
        if Path(str(argv[0])).name == "git" and _held():
            where = [f"{Path(f.filename).name}:{f.name}" for f in traceback.extract_stack()[-9:-1]]
            seen.append(f"git {' '.join(map(str, argv[1:]))} <- {' < '.join(where[::-1])}")
        real(self, args, *a, **k)

    monkeypatch.setattr(subprocess.Popen, "__init__", init)
    return seen


def _git(repo: Path, *argv: str) -> str:
    p = subprocess.run(["git", "-C", str(repo), *argv], check=True, capture_output=True, text=True)
    return p.stdout.strip()


def _init(repo: Path) -> None:
    assert run_cli(repo, "init", agent=A)[0] == 0
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "adopt")


def _commit(repo: Path, path: str, message: str) -> str:
    (repo / path).parent.mkdir(parents=True, exist_ok=True)
    (repo / path).write_text(message + "\n")
    _git(repo, "add", path)
    _git(repo, "commit", "-qm", message)
    return _git(repo, "rev-parse", "HEAD")


def _task(repo: Path, item: str, *extra: str) -> None:
    code, out, err = run_cli(repo, "task", "add", item, "--title", item, *extra, agent=A)
    assert code == 0, out + err


def test_a_claim_runs_no_git_under_the_lock(repo, under_lock, monkeypatch):
    monkeypatch.chdir(repo)
    _init(repo)
    _task(repo, "T1", "--globs", "src/a.py")
    got = claim(repo, "T1", no_worktree=True, agent=A)
    assert got.exit == 0, got.data
    assert under_lock == []
    assert EventLog(repo, A).clone_id(create=False)  # the claim still records its clone


def test_an_event_commit_runs_no_git_under_the_lock(repo, under_lock, monkeypatch):
    monkeypatch.chdir(repo)
    _init(repo)
    _task(repo, "T1", "--globs", "src/a.py")
    log = EventLog(repo, A)
    cfg = Config.load(repo)
    got = EC.commit_at(log, cfg, "stop", "stop")
    assert got.get("events_committed"), got
    assert under_lock == []
    assert EC.uncommitted_shards(repo) == []


def test_a_blob_whose_event_is_being_written_is_not_called_nobodys(repo, monkeypatch):
    """Blobs are listed outside the lock, and one is written just before its event: the
    commit waits for the writers to leave before it names a blob as nobody's."""
    monkeypatch.chdir(repo)
    _init(repo)
    _task(repo, "T1", "--globs", "src/a.py")
    log = EventLog(repo, A)
    hexd = "a" * 64
    blob = repo / EC.BLOBS / "aa" / f"{hexd}.json"
    blob.parent.mkdir(parents=True, exist_ok=True)
    blob.write_text("{}\n")
    holds: list[int] = []

    @contextlib.contextmanager
    def hold():
        with log.transaction():
            holds.append(1)
            if len(holds) == 2:  # the writer finished between the listing and this hold
                log.append("session.note", "s", {"text": f"sha256:{hexd}"})
            yield

    sha, note = EC.commit_shards(repo, "stop", hold=hold)
    assert sha, note
    assert "no event names" not in note


@pytest.mark.parametrize("globs", ["", "src/a.py,src/missing.py", ["src/a.py", "src/missing.py"]])
def test_filing_a_bug_runs_no_git_under_the_lock(repo, under_lock, monkeypatch, globs):
    monkeypatch.chdir(repo)
    _init(repo)
    _commit(repo, "src/a.py", "a")
    _task(repo, "T1", "--globs", "src/a.py")
    got = bug_found(repo, summary="src/a.py is wrong", item="T1", id="B1", globs=globs, agent=A)
    assert got.exit == 0, got.data
    assert got.data["fix_task_filed"]
    missing = [w for w in got.data["glob_warnings"] if "names no tracked file" in w]
    assert bool(missing) == bool(globs)
    assert under_lock == []


def test_recording_a_landing_runs_no_git_under_the_lock(repo, under_lock, monkeypatch):
    monkeypatch.chdir(repo)
    _init(repo)
    _task(repo, "T1", "--globs", "src/**")
    sha = _commit(repo, "src/a.py", "T1: work")
    got = update(repo, "T1", ItemEdit(landed=sha, landed_paths=["src/a.py"]), agent=A)
    assert got.exit == 0, got.data
    assert under_lock == []


def test_a_rebind_runs_no_git_under_the_lock(repo, under_lock, monkeypatch, tmp_path):
    monkeypatch.chdir(repo)
    _init(repo)
    _task(repo, "T1", "--globs", "src/a.py")
    assert claim(repo, "T1", no_worktree=True, agent=A).exit == 0
    tree = tmp_path / "elsewhere"
    _git(repo, "worktree", "add", "-q", "-b", "side", str(tree))
    under_lock.clear()
    got = update(repo, "T1", ItemEdit(worktree=str(tree)), agent=A)
    assert got.exit == 0, got.data
    assert got.data["branch"] == "side"
    assert under_lock == []


def test_closing_a_worked_phase_runs_no_git_under_the_lock(repo, under_lock, monkeypatch):
    monkeypatch.chdir(repo)
    _init(repo)
    assert run_cli(repo, "phase", "add", "P1", "--title", "P1", agent=A)[0] == 0
    _task(repo, "T1", "--phase", "P1", "--globs", "src/**")
    sha = _commit(repo, "src/a.py", "T1: work")
    assert update(repo, "T1", ItemEdit(landed=sha), agent=A).exit == 0
    EventLog(repo, A).append("item.completed", "T1", {"kind": "task", "sha": sha})
    under_lock.clear()
    got = phase_close(repo, "P1", dry_run=True, agent=A)
    assert got.exit == 0, got.data
    assert under_lock == []


def _once_after(monkeypatch, module, name: str, then) -> list:
    """Run ``then`` once, right after the first call of ``module.name``: another writer
    getting in between a question asked before the lock and the lock itself."""
    real = getattr(module, name)
    calls: list[tuple] = []

    def wrapped(*args, **kwargs):
        got = real(*args, **kwargs)
        calls.append(args)
        if len(calls) == 1:
            then()
        return got

    monkeypatch.setattr(module, name, wrapped)
    return calls


def test_an_input_changed_before_the_lock_is_asked_again_outside_it(repo, under_lock, monkeypatch):
    monkeypatch.chdir(repo)
    _init(repo)
    _task(repo, "T1", "--globs", "src/**")
    sha = _commit(repo, "src/a.py", "T1: work")

    def widen() -> None:
        EventLog(repo, A).append("task.updated", "T1", {"globs": ["src/**", "docs/**"]})

    calls = _once_after(monkeypatch, LD, "check", widen)
    got = update(repo, "T1", ItemEdit(landed=sha), agent=A)
    assert got.exit == 0, got.data
    assert [c[1].globs for c in calls] == [["src/**"], ["src/**", "docs/**"]]
    assert under_lock == []


def test_a_bug_whose_item_moved_before_the_lock_is_scoped_again_outside_it(
    repo, under_lock, monkeypatch
):
    monkeypatch.chdir(repo)
    _init(repo)
    _commit(repo, "src/a.py", "a")
    _task(repo, "T1", "--globs", "src/a.py")

    def widen() -> None:
        EventLog(repo, A).append("task.updated", "T1", {"globs": ["src/**"]})

    _once_after(monkeypatch, BT, "fix_task_globs", widen)
    got = bug_found(repo, summary="it is wrong", item="T1", id="B1", agent=A)
    assert got.exit == 0, got.data
    fix = fold(EventLog(repo, A).read_all(), strict=False).items[got.data["fix_task"]]
    assert fix.globs == ["src/**"]
    assert under_lock == []


def test_a_task_finished_before_the_lock_is_asked_about_outside_it(repo, under_lock, monkeypatch):
    monkeypatch.chdir(repo)
    _init(repo)
    assert run_cli(repo, "phase", "add", "P1", "--title", "P1", agent=A)[0] == 0
    _task(repo, "T1", "--phase", "P1", "--globs", "src/**")
    sha = _commit(repo, "src/a.py", "T1: work")
    assert update(repo, "T1", ItemEdit(landed=sha), agent=A).exit == 0
    EventLog(repo, A).append("item.completed", "T1", {"kind": "task", "sha": sha})
    under_lock.clear()

    def another_sha() -> None:
        head = _git(repo, "rev-parse", "HEAD")
        EventLog(repo, A).append("item.completed", "T1", {"kind": "task", "sha": head})

    _commit(repo, "src/b.py", "later")
    under_lock.clear()
    calls = _once_after(monkeypatch, PC, "ask_landings", another_sha)
    got = phase_close(repo, "P1", dry_run=True, agent=A)
    assert got.exit == 0, got.data
    assert [c[0].items["T1"].merged_sha for c in calls][-1] == _git(repo, "rev-parse", "HEAD")
    assert len(calls) == 2
    assert under_lock == []


def test_a_bare_claim_records_a_clone_id_made_while_it_waited(repo, monkeypatch):
    """The clone id is asked before the lock; one a peer made meanwhile is still recorded."""
    monkeypatch.chdir(repo)
    _init(repo)
    _task(repo, "T1", "--globs", "src/a.py")
    holder = bare_agent_id(repo)
    (repo / ".ddflow" / "local" / "clone-id").unlink(missing_ok=True)
    _once_after(monkeypatch, LC, "_prepare_clone", lambda: EventLog(repo, A).clone_id())
    got = claim(repo, "T1", no_worktree=True, agent=holder)
    assert got.exit == 0, got.data
    lease = fold(EventLog(repo, A).read_all(), strict=False).items["T1"].lease
    assert lease.clone == EventLog(repo, A).clone_id(create=False) != ""


def test_an_empty_restriction_does_not_drop_the_landing_of_the_same_update(repo, monkeypatch):
    monkeypatch.chdir(repo)
    _init(repo)
    _task(repo, "T1", "--globs", "src/**")
    sha = _commit(repo, "src/a.py", "T1: work")
    got = update(repo, "T1", ItemEdit(landed=sha, landed_paths=[]), agent=A)
    assert got.exit == 0, got.data
    assert fold(EventLog(repo, A).read_all(), strict=False).items["T1"].landed_after == sha


def test_a_restriction_already_held_does_not_drop_the_other_edits(repo, monkeypatch):
    monkeypatch.chdir(repo)
    _init(repo)
    _task(repo, "T1", "--globs", "src/**")
    sha = _commit(repo, "src/a.py", "T1: work")
    assert update(repo, "T1", ItemEdit(landed=sha, landed_paths=["src/a.py"]), agent=A).exit == 0
    got = update(repo, "T1", ItemEdit(title="renamed", landed_paths=["src/a.py"]), agent=A)
    assert got.exit == 0, got.data
    assert fold(EventLog(repo, A).read_all(), strict=False).items["T1"].title == "renamed"


def _claimed_with_a_tree(repo: Path, tmp_path: Path, agent: str) -> Path:
    """T1 claimed by ``agent`` without a worktree, and a linked tree to rebind it to."""
    _task(repo, "T1", "--globs", "src/**")
    assert claim(repo, "T1", no_worktree=True, agent=agent).exit == 0
    tree = tmp_path / "elsewhere"
    _git(repo, "worktree", "add", "-q", "-b", "side", str(tree))
    return tree


def test_a_bare_holder_with_no_clone_id_rebinds_without_git_under_the_lock(
    repo, under_lock, monkeypatch, tmp_path
):
    monkeypatch.chdir(repo)
    _init(repo)
    holder = bare_agent_id(repo)
    tree = _claimed_with_a_tree(repo, tmp_path, holder)
    (repo / ".ddflow" / "local" / "clone-id").unlink(missing_ok=True)
    under_lock.clear()
    got = update(repo, "T1", ItemEdit(worktree=str(tree)), agent=holder)
    assert got.exit == 0, got.data
    assert under_lock == []


def test_an_edit_of_another_item_asks_a_rebind_again(repo, under_lock, monkeypatch, tmp_path):
    """Whether another item has let a tree go is judged from its fields and git: an edit of
    that item between the question and the lock asks again."""
    from ddflow.api.items import _edit_rebind as REBIND  # not on the pre-fix tree

    monkeypatch.chdir(repo)
    _init(repo)
    tree = _claimed_with_a_tree(repo, tmp_path, A)
    _task(repo, "T2", "--globs", "docs/**")
    under_lock.clear()

    def edit_other() -> None:
        EventLog(repo, A).append("task.updated", "T2", {"priority": 1})

    calls = _once_after(monkeypatch, REBIND, "_tree_at", edit_other)
    got = update(repo, "T1", ItemEdit(worktree=str(tree)), agent=A)
    assert got.exit == 0, got.data
    assert len(calls) == 2
    assert under_lock == []


@pytest.mark.parametrize("paths", [[], ["src/a.py"]])
def test_a_restriction_that_changes_nothing_does_not_drop_a_rebind(
    repo, monkeypatch, tmp_path, paths
):
    monkeypatch.chdir(repo)
    _init(repo)
    tree = _claimed_with_a_tree(repo, tmp_path, A)
    sha = _commit(repo, "src/a.py", "T1: work")
    landing = ItemEdit(landed=sha, landed_paths=paths or None)
    assert update(repo, "T1", landing, agent=A).exit == 0
    got = update(repo, "T1", ItemEdit(worktree=str(tree), landed_paths=paths), agent=A)
    assert got.exit == 0, got.data
    assert got.data["branch"] == "side"


def test_a_lease_that_lapses_before_the_decision_rebinds_without_git_under_the_lock(
    repo, under_lock, monkeypatch, tmp_path
):
    """Time alone turns the refusal into a rebind, with no event to ask again for."""
    from ddflow.api.items import _edit_rebind as REBIND  # not on the pre-fix tree

    monkeypatch.chdir(repo)
    _init(repo)
    tree = _claimed_with_a_tree(repo, tmp_path, A)
    real, asked_at = REBIND.CLOCK.wall, []

    class Lapsing:
        def wall(self) -> float:
            asked_at.append(None)
            return real() + (10**7 if len(asked_at) > 1 else 0)

    monkeypatch.setattr(REBIND, "CLOCK", Lapsing())
    under_lock.clear()
    got = update(repo, "T1", ItemEdit(worktree=str(tree)), agent="agent-b")
    assert got.exit == 0, got.data
    assert under_lock == []
