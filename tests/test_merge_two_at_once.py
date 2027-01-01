"""Two merges, or a merge and an event-log commit, in one checkout at once.

B5fba98f087: the second one deleted the first one's MERGE_MSG while its commit-msg hook ran, so
the first failed with its files left staged in the primary checkout. Bf355bd43db: an event-log
commit in that window became the merge commit itself, without the item's files. Real processes,
real git, scratch repositories only.
"""

from __future__ import annotations

import multiprocessing as mp
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest
from helpers import requires_no_check

from ddflow.config import Config
from ddflow.infra import git as G
from ddflow.infra import worktree as W
from ddflow.services import eventcommit as EC

EVENTS = ".ddflow/events"
WAIT = 60
ROOT = Path(__file__).resolve().parents[1]


def run(repo: Path, *args: str) -> str:
    r = G.run(repo, *args)
    assert r.ok, (args, r.err)
    return r.out


def make_repo(tmp_path: Path, items=("a", "b"), files: int = 6) -> Path:
    """`main`, one branch per item, and somebody's uncommitted event line in the primary."""
    repo = tmp_path / "proj"
    (repo / EVENTS).mkdir(parents=True)
    run(repo, "init", "-q", "-b", "main")
    run(repo, "config", "user.email", "t@example.com")
    run(repo, "config", "user.name", "T")
    (repo / EVENTS / "x.jsonl").write_text('{"n": 1}\n')
    (repo / "code.py").write_text("base\n")
    (repo / "gone.py").write_text("to be deleted\n")
    (repo / "notes.md").write_text("notes\n")
    run(repo, "add", "-A")
    run(repo, "commit", "-qm", "init")
    for name in items:
        run(repo, "checkout", "-q", "-b", name, "main")
        for i in range(files):
            (repo / f"{name}_{i}.py").write_text(f"{name} {i}\n")
        if name == items[0]:
            (repo / "code.py").write_text("changed by the item\n")
            (repo / "gone.py").unlink()
        run(repo, "add", "-A")
        run(repo, "commit", "-qm", f"work of {name}")
        run(repo, "checkout", "-q", "main")
    (repo / EVENTS / "x.jsonl").write_text('{"n": 1}\n{"n": 2}\n')
    return repo


def hook(repo: Path, name: str, body: str) -> Path:
    path = repo / ".git" / "hooks" / name
    path.parent.mkdir(exist_ok=True)
    path.write_text("#!/bin/sh\n" + body)
    path.chmod(0o755)
    return path


def until(pred, secs: float = WAIT) -> None:
    end = time.monotonic() + secs
    while time.monotonic() < end and not pred():
        time.sleep(0.02)
    assert pred(), "the awaited state never came"


def _merge(repo: str, name: str, started, out) -> None:
    started.set()
    r = W.merge_into(Path(repo), Config(), "main", name, message=f"merge {name}")
    out.put((name, r.ok, r.err or r.out))


def _events(repo: str, started, out) -> None:
    started.set()
    out.put(("events", *EC.commit_shards(Path(repo), "door", wait_s=WAIT)))


def _start(target, *args):
    ctx = mp.get_context("spawn")
    started, out = ctx.Event(), ctx.Queue()
    p = ctx.Process(target=target, args=(*args, started, out), daemon=True)
    p.start()
    return p, started, out


def dirt(repo: Path) -> list[str]:
    return G.run(repo, "status", "--porcelain", "--untracked-files=all").out.split("\n")


def landed(repo: Path, name: str, files: int = 6) -> bool:
    on_main = run(repo, "ls-tree", "--name-only", "main").split()
    return G.run(repo, "merge-base", "--is-ancestor", name, "main").ok and all(
        f"{name}_{i}.py" in on_main for i in range(files)
    )


@pytest.mark.parametrize("round_", range(4))
def test_two_merges_started_together_both_land(tmp_path, round_):
    repo = make_repo(tmp_path)
    one, up_a, out_a = _start(_merge, str(repo), "a")
    two, up_b, out_b = _start(_merge, str(repo), "b")
    assert up_a.wait(WAIT) and up_b.wait(WAIT)
    results = [out_a.get(timeout=WAIT), out_b.get(timeout=WAIT)]
    one.join(WAIT), two.join(WAIT)
    assert all(ok for _, ok, _ in results), results
    assert landed(repo, "a") and landed(repo, "b")
    assert dirt(repo) == ["M .ddflow/events/x.jsonl"], "only the uncommitted event line is left"


def _held_merge(repo: Path):
    """Merge `a` in a process of its own, stopped inside its commit-msg hook (git has staged the
    files and written MERGE_HEAD and MERGE_MSG) until the returned function is called."""
    inside, go = repo / ".git" / "inside", repo / ".git" / "go"
    hook(
        repo,
        "commit-msg",
        f'touch "{inside}"\nn=0\nwhile [ ! -f "{go}" ] && [ $n -lt 600 ]; do sleep 0.1; n=$((n+1)); done\n',
    )
    p, _, out = _start(_merge, str(repo), "a")
    until(inside.exists)
    return p, out, go.touch


def test_a_merge_waits_for_the_one_that_is_running(tmp_path):
    repo = make_repo(tmp_path)
    first, out_a, release = _held_merge(repo)
    second, started, out_b = _start(_merge, str(repo), "b")
    assert started.wait(WAIT)
    time.sleep(1.0)  # the window in which the second merge used to break the first
    assert out_b.empty(), "the second merge must wait, not fail and not merge"
    release()
    assert out_a.get(timeout=WAIT)[1] and out_b.get(timeout=WAIT)[1]
    first.join(WAIT), second.join(WAIT)
    assert landed(repo, "a") and landed(repo, "b")


def test_an_event_commit_waits_for_a_running_merge_and_never_swallows_it(tmp_path):
    repo = make_repo(tmp_path)
    first, out_a, release = _held_merge(repo)
    door, started, out_e = _start(_events, str(repo))
    assert started.wait(WAIT)
    time.sleep(1.0)
    assert out_e.empty(), "the event-log commit must wait for the merge"
    release()
    _, ok, said = out_a.get(timeout=WAIT)
    _, sha, note = out_e.get(timeout=WAIT)
    first.join(WAIT), door.join(WAIT)
    assert ok, said
    assert sha and not note, note
    assert landed(repo, "a")
    assert len(run(repo, "log", "-1", "--format=%P", sha).split()) == 1, "events never merge"
    assert dirt(repo) == [""]


def test_an_event_commit_that_cannot_wait_leaves_the_merge_alone(tmp_path):
    repo = make_repo(tmp_path)
    first, out_a, release = _held_merge(repo)
    sha, note = EC.commit_shards(repo, "door", wait_s=0.2)
    assert sha == "" and "another merge or event-log commit ran in this checkout" in note
    release()
    assert out_a.get(timeout=WAIT)[1]
    first.join(WAIT)


def test_a_merge_that_waited_too_long_is_refused_with_nothing_merged(tmp_path):
    repo = make_repo(tmp_path)
    first, out_a, release = _held_merge(repo)
    cfg = Config()
    cfg.worktree.merge_wait_s = 0.2
    r = W.merge_into(repo, cfg, "main", "b", message="merge b")
    assert not r.ok and not r.attempted and r.code == W.GIT_REFUSED
    assert "merge_wait_s" in r.err and "nothing was merged" in r.err
    release()
    assert out_a.get(timeout=WAIT)[1]
    first.join(WAIT)
    assert W.merge_into(repo, Config(), "main", "b", message="merge b").ok


def test_the_lock_is_one_per_checkout_and_a_holder_may_take_it_again(tmp_path):
    (tmp_path / "1").mkdir(), (tmp_path / "2").mkdir()
    one, two = make_repo(tmp_path / "1"), make_repo(tmp_path / "2")
    with W.merge_lock(one, 0), W.merge_lock(one, 0), W.merge_lock(two, 0):
        assert W.merge_into(one, Config(), "main", "a", message="m").ok
    with W.merge_lock(tmp_path, 0):  # not a repository: nothing to protect, nothing raised
        pass


def test_a_checkout_git_cannot_answer_for_is_never_merged_into_unlocked(tmp_path, monkeypatch):
    """A lookup that failed (a timeout under load) is not "no repository here"."""
    repo = make_repo(tmp_path)
    real = W.git

    def cannot_say(tree, *args, **kw):
        if "--absolute-git-dir" in args:
            return G.GitResult(-1, "", "git rev-parse timed out", unavailable=True, timed_out=True)
        return real(tree, *args, **kw)

    monkeypatch.setattr(W, "git", cannot_say)
    head = run(repo, "rev-parse", "main")
    r = W.merge_into(repo, Config(), "main", "a", message="merge a")
    assert not r.ok and not r.attempted and "git could not say where it is" in r.err
    sha, note = EC.commit_shards(repo, "door")
    assert sha == "" and "git could not say where it is" in note
    assert run(repo, "rev-parse", "main") == head


def test_a_lock_file_that_cannot_be_opened_is_a_refusal_not_a_crash(tmp_path, monkeypatch):
    from ddflow.infra.worktree import _mergelock as ML

    repo = make_repo(tmp_path)
    head = run(repo, "rev-parse", "main")

    def full(*_a, **_kw):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(ML.RFS, "file_lock", full)
    r = W.merge_into(repo, Config(), "main", "a", message="merge a")
    assert not r.ok and not r.attempted and "No space left" in r.err
    sha, note = EC.commit_shards(repo, "door")
    assert sha == "" and "No space left" in note
    assert run(repo, "rev-parse", "main") == head


def test_an_error_inside_the_lock_is_not_taken_for_one_of_the_lock(tmp_path):
    repo = make_repo(tmp_path)
    with pytest.raises(PermissionError), W.merge_lock(repo, 0):
        raise PermissionError(13, "of the work itself")
    with W.merge_lock(repo, 0):  # and it was released
        pass


# ---- through `ddflow merge` ------------------------------------------------------------------


def _item(repo: Path, name: str) -> Path:
    import json

    from conftest import run_cli

    assert run_cli(repo, "task", "add", name, "--title", f"{name} fixture")[0] == 0
    code, out, err = run_cli(repo, "--json", "claim", name)
    assert code == 0, out + err
    tree = Path(json.loads(out)["worktree"])
    (tree / f"{name}.py").write_text(f"{name}\n")
    run(tree, "add", f"{name}.py")
    run(tree, "commit", "-qm", f"feat: {name}")
    return tree


def test_the_recorded_landing_leaves_out_what_landed_while_it_waited(repo, monkeypatch):
    """`landed_before..landed_after` is what a port re-applies: another lane's merge that this
    one waited for is not part of it."""
    import threading

    from conftest import run_cli

    from ddflow.api import lifecycle as LC
    from ddflow.core.model import fold
    from ddflow.infra.log import EventLog

    monkeypatch.delenv("DDFLOW_AGENT", raising=False)
    run_cli(repo, "init")
    requires_no_check(repo)
    run(repo, "add", ".ddflow")
    run(repo, "commit", "-qm", "chore: adopt")
    _item(repo, "T1")
    said, done = [], []
    with W.merge_lock(repo, 0):
        waiting = threading.Thread(
            target=lambda: done.append(LC.merge(repo, "T1", on_progress=said.append))
        )
        waiting.start()
        until(lambda: any("waiting for another merge" in s for s in said))
        (repo / "peer.py").write_text("another lane's landing\n")
        run(repo, "add", "peer.py")
        run(repo, "commit", "-qm", "peer landed")
        peer = run(repo, "rev-parse", "HEAD")
    waiting.join(WAIT)
    assert done and done[0].exit == 0, done
    it = fold(EventLog(repo).read_all(), strict=False).items["T1"]
    assert run(repo, "merge-base", "--is-ancestor", peer, it.landed_before) == ""
    changed = run(repo, "diff", "--name-only", it.landed_before, it.landed_after).split()
    assert "T1.py" in changed and "peer.py" not in changed


def test_a_landing_that_cannot_get_its_turn_is_refused_and_records_no_failure(repo, monkeypatch):
    import threading

    from conftest import run_cli

    from ddflow.core.model import fold
    from ddflow.infra.log import EventLog

    monkeypatch.delenv("DDFLOW_AGENT", raising=False)
    run_cli(repo, "init")
    requires_no_check(repo)
    run_cli(repo, "config", "--set", "worktree.merge_wait_s", "0.2")
    run(repo, "add", ".ddflow")
    run(repo, "commit", "-qm", "chore: adopt")
    _item(repo, "T1")
    got = []
    with W.merge_lock(repo, 0):
        t = threading.Thread(target=lambda: got.append(run_cli(repo, "merge", "T1")))
        t.start()
        t.join(WAIT)
    code, out, err = got[0]
    assert code == 3 and "merge_wait_s" in out + err, out + err
    it = fold(EventLog(repo).read_all(), strict=False).items["T1"]
    assert it.gates.get("merge") is None, "the branch was not judged"
    assert run_cli(repo, "merge", "T1")[0] == 0


def _cli(repo: Path, agent: str, *args: str) -> tuple[subprocess.Popen, Path]:
    """`ddflow <args>` as ``agent`` in a process of its own, and the file its output goes to."""
    env = {**os.environ, "PYTHONPATH": str(ROOT), "DDFLOW_AGENT": agent}
    said = repo.parent / f"{agent}.out"
    with said.open("w") as out:
        p = subprocess.Popen(
            [sys.executable, "-m", "ddflow", *args],
            cwd=repo, env=env, stdout=out, stderr=subprocess.STDOUT,
        )  # fmt: skip
    return p, said


def _by(repo: Path, agent: str, *args: str) -> str:
    p, said = _cli(repo, agent, *args)
    assert p.wait(2 * WAIT) == 0, said.read_text()
    return said.read_text()


def test_two_lanes_running_ddflow_merge_at_once_both_land(repo):
    """2026-12-24 16:44, in the order it happened. Lane 1's `git merge` stages its files. Lane 2's
    `ddflow merge` begins to commit its event shard: no MERGE_HEAD yet, so nothing looks open.
    Lane 1's git writes MERGE_HEAD and MERGE_MSG and runs the commit-msg hook; lane 2's commit
    ends and deletes both. Lane 1 died with "Could not read from '.git/MERGE_MSG'" and its files
    left staged, lane 2 was refused over them, and main held only commits titled "events: merge"
    for two items that had not landed.

    The hooks hold each lane at its step until the other has done its own; a lane that waits its
    turn instead lets them go."""
    _by(repo, "lane-0", "init")
    requires_no_check(repo)
    run(repo, "add", ".ddflow")
    run(repo, "commit", "-qm", "chore: adopt")
    for name, agent in (("T1", "lane-1"), ("T2", "lane-2")):
        _by(repo, agent, "task", "add", name, "--title", f"{name} fixture")
        _by(repo, agent, "claim", name)
        tree = repo / ".ddflow" / "worktrees" / name
        (tree / f"{name}.py").write_text(f"{name}\n")
        run(tree, "add", f"{name}.py")
        run(tree, "commit", "-qm", f"feat: {name}")
    marks = repo / ".git" / "step"
    marks.mkdir()

    def step(lane: str, done: str, wait_for: str) -> str:
        return (
            f'[ "$DDFLOW_AGENT" = {lane} ] || exit 0\n[ -f "{marks}/{done}" ] && exit 0\n'
            f'touch "{marks}/{done}"\nn=0\n'
            f'while [ ! -f "{marks}/{wait_for}" ] && [ $n -lt 600 ]; do sleep 0.1; n=$((n+1)); done\n'
        )

    hook(repo, "pre-merge-commit", step("lane-1", "staged", "committing"))
    hook(repo, "prepare-commit-msg", step("lane-2", "committing", "merging"))
    hook(repo, "commit-msg", step("lane-1", "merging", "committed"))
    first, said_1 = _cli(repo, "lane-1", "merge", "T1")
    until((marks / "staged").exists)
    at = run(repo, "rev-parse", "main")
    second, said_2 = _cli(repo, "lane-2", "merge", "T2")
    until(
        lambda: (
            "waiting for another merge" in said_2.read_text()
            or run(repo, "rev-parse", "main") != at
            or second.poll() is not None
        )
    )
    moved = run(repo, "rev-parse", "main") != at
    if moved:  # lane 2's commit deletes the merge's state only after it moved main
        until(lambda: not (repo / ".git" / "MERGE_HEAD").exists())
    for mark in ("committing", "merging", "committed"):
        (marks / mark).touch()
    codes = [first.wait(2 * WAIT), second.wait(2 * WAIT)]
    assert codes == [0, 0], said_1.read_text() + said_2.read_text()
    assert not moved, "lane 2 committed while lane 1's merge was open"
    for name in ("T1", "T2"):
        assert run(repo, "show", f"main:{name}.py") == name
    assert run(repo, "diff", "--cached", "--name-only") == ""
    for name in ("T1", "T2"):  # a commit titled as a merge comes after that merge
        for sha in run(repo, "log", "--format=%H", f"--grep=^events: merge {name}", "main").split():
            assert G.run(repo, "cat-file", "-e", f"{sha}:{name}.py").ok, sha


def test_the_event_commit_before_a_merge_that_fails_is_not_titled_as_the_merge(repo, monkeypatch):
    from conftest import run_cli

    monkeypatch.delenv("DDFLOW_AGENT", raising=False)
    run_cli(repo, "init")
    requires_no_check(repo)
    run(repo, "add", ".ddflow")
    run(repo, "commit", "-qm", "chore: adopt")
    _item(repo, "T1")
    refuses = hook(repo, "pre-merge-commit", "exit 1\n")
    assert run_cli(repo, "merge", "T1")[0] != 0
    refuses.unlink()
    titles = run(repo, "log", "--format=%s", "main").splitlines()
    assert "events: before merging T1" in titles
    assert not [t for t in titles if t.startswith("events: merge T1")], titles


def test_a_lane_that_lands_right_after_another_is_no_part_of_its_landing(repo):
    """B9c438f9e6d, 2026-11-27 15:18: between lane 1's `git merge` and the read of the commit it
    made, lane 2 landed. Lane 1's item recorded lane 2's commit as its own, so completion judged
    a documents item by the other item's test file.

    Lane 1's post-merge hook holds it at that point until lane 2 landed or waits its turn."""
    from ddflow.core.model import fold
    from ddflow.infra.log import EventLog

    _by(repo, "lane-0", "init")
    requires_no_check(repo)
    run(repo, "add", ".ddflow")
    run(repo, "commit", "-qm", "chore: adopt")
    for name, agent in (("T1", "lane-1"), ("T2", "lane-2")):
        _by(repo, agent, "task", "add", name, "--title", f"{name} fixture")
        _by(repo, agent, "claim", name)
        tree = repo / ".ddflow" / "worktrees" / name
        (tree / f"{name}.py").write_text(f"{name}\n")
        run(tree, "add", f"{name}.py")
        run(tree, "commit", "-qm", f"feat: {name}")
    merged, go = repo / ".git" / "step-merged", repo / ".git" / "step-go"
    hook(
        repo,
        "post-merge",
        f'[ "$DDFLOW_AGENT" = lane-1 ] || exit 0\n[ -f "{merged}" ] && exit 0\ntouch "{merged}"\n'
        f'n=0\nwhile [ ! -f "{go}" ] && [ $n -lt 600 ]; do sleep 0.1; n=$((n+1)); done\n',
    )
    first, said_1 = _cli(repo, "lane-1", "merge", "T1")
    until(merged.exists)
    second, said_2 = _cli(repo, "lane-2", "merge", "T2")
    until(
        lambda: (
            "waiting for another merge" in said_2.read_text()
            or G.run(repo, "cat-file", "-e", "main:T2.py").ok
        )
    )
    go.touch()
    codes = [first.wait(2 * WAIT), second.wait(2 * WAIT)]
    assert codes == [0, 0], said_1.read_text() + said_2.read_text()
    items = fold(EventLog(repo).read_all(), strict=False).items
    for name in ("T1", "T2"):
        it = items[name]
        changed = run(repo, "diff", "--name-only", it.landed_before, it.landed_after).split()
        own = [f for f in changed if not f.startswith(".ddflow/")]
        assert own == [f"{name}.py"], (name, changed)
        assert it.merged_sha == it.landed_after
