"""A merge is killed, or git gives no answer, at any step: the next merge takes it up by itself.

Found by ending the process and by timing git out at EVERY git call and file write of a merge, of
its put-back and of the recovery (about 4,400 faults; the three strategies, a deleted merge state,
leftovers with and without markers, a target no checkout holds). Here: one test per class of
failure that sweep found, and a sample of the sweep itself. Scratch repositories only.
"""

from __future__ import annotations

import json
import multiprocessing as mp
import os
from pathlib import Path

import pytest
from test_merge_leaves_nothing import DELETES, dirty_repo, killed, merge, snapshot
from test_merge_two_at_once import hook, landed, run

from ddflow.adapters import procscan
from ddflow.config import Config
from ddflow.infra import fsio as RFS
from ddflow.infra import git as G
from ddflow.infra import worktree as W
from ddflow.infra.worktree import _merge_provenance as MP
from ddflow.infra.worktree import _mergeleft as LEFT
from ddflow.infra.worktree import _mergeroll as RB
from ddflow.infra.worktree._mergeroll_git import OWN_LOCK

TIMED_OUT = G.GitResult(-1, "", "git timed out after 300s", unavailable=True, timed_out=True)
#: The file operations that change the checkout or git's own files.
WRITES = [
    (RFS, "atomic_write"),
    (RFS, "replace_path"),
    (RFS, "rmtree_owned"),
    (RB, "move_path_nofollow"),
    (RB, "new_private_dir"),
    (RB, "write_file_exclusive"),
    (MP, "_release_lock_file"),
]


def fault(step: int, how: str) -> list[int]:
    """Make the ``step``-th git call or file write fail: the process ends there (``killed``), or
    git gives no answer (``no answer``). The count of steps so far is returned, live."""
    seen = [0]

    def wrap(real, is_git):
        def call(*a, **kw):
            seen[0] += 1
            if seen[0] == step and how == "killed":
                os._exit(9)
            if seen[0] == step and is_git:
                return TIMED_OUT
            return real(*a, **kw)

        return call

    W.git = wrap(W.git, True)
    for module, name in WRITES:
        setattr(module, name, wrap(getattr(module, name), False))
    return seen


def _merge_with_fault(repo: str, step: int, how: str, out) -> None:
    seen = fault(step, how)
    cfg = Config()
    cfg.worktree.stash_retry_pause_s = 0.0
    try:
        W.merge_into(Path(repo), cfg, "main", "a", message="merge a")
    except G.GitError:
        pass  # the repository itself could not be found: nothing was begun
    out.put(seen[0])


def in_child(repo: Path, step: int, how: str) -> int:
    ctx = mp.get_context("spawn")
    out = ctx.SimpleQueue()
    p = ctx.Process(target=_merge_with_fault, args=(str(repo), step, how, out))
    p.start()
    p.join(120)
    assert p.exitcode in (0, 9)
    return 0 if p.exitcode else out.get()


def deletes_state_once(repo: Path) -> None:
    """Another process deletes the merge's state, so the merge goes through its put-back."""
    once = repo / ".git" / "once"
    body = DELETES["head and message"]
    hook(
        repo, "commit-msg", f'G="{repo}/.git"\n[ -f "{once}" ] && exit 0\ntouch "{once}"\n{body}\n'
    )


def taken_up(repo: Path) -> None:
    """Both items land with no cleaning by hand, and nothing of anybody's is lost or left."""
    for name in ("b", "a"):
        r = merge(repo, name)
        if not r.ok:  # once is allowed: what was left is named, and then out of the way
            r = merge(repo, name)
        assert r.ok, r.err
        assert landed(repo, name)
    assert (repo / "notes.md").read_text() == "somebody is writing here\n"
    assert (repo / "draft.txt").read_text() == "untracked draft\n"
    assert not (repo / "gone.py").exists()
    assert run(repo, "diff", "--cached", "--name-only") == ""
    left = [n for n in ("index.lock", "MERGE_HEAD", "MERGE_MSG") if (repo / ".git" / n).exists()]
    assert not left
    assert not [p for p in repo.glob(".ddflow-put-back-*") if (p / "CAPTURE").exists()]


@pytest.mark.parametrize("how", ["killed", "no answer"])
@pytest.mark.parametrize("part", range(10))
def test_a_fault_at_any_step_is_taken_up_by_the_next_merge(tmp_path, part, how):
    whole = dirty_repo(tmp_path)
    deletes_state_once(whole)
    steps = in_child(whole, -1, how)
    assert steps > 100, "the put-back never ran"
    (tmp_path / "again").mkdir()
    repo = dirty_repo(tmp_path / "again")
    deletes_state_once(repo)
    in_child(repo, 1 + part * steps // 10 + part, how)
    taken_up(repo)


# ---- one test per class of failure -----------------------------------------------------------


@pytest.mark.parametrize("name", ["index.lock", "MERGE_HEAD.lock"])
def test_a_git_lock_a_killed_put_back_left_is_removed_by_the_next_merge(tmp_path, name):
    repo = dirty_repo(tmp_path)
    (repo / ".git" / name).write_bytes(OWN_LOCK)
    assert merge(repo).ok
    assert not (repo / ".git" / name).exists()


def test_a_git_lock_that_is_not_ddflows_is_never_removed(tmp_path):
    repo = dirty_repo(tmp_path)
    (repo / ".git" / "index.lock").write_bytes(b"")
    assert not merge(repo).ok
    assert (repo / ".git" / "index.lock").exists()


def test_a_record_git_could_not_locate_is_not_thrown_away(tmp_path, monkeypatch):
    repo = dirty_repo(tmp_path)
    killed(repo)
    real = W.git
    monkeypatch.setattr(
        W, "git", lambda t, *a, **k: TIMED_OUT if LEFT.RECORD in a else real(t, *a, **k)
    )
    before = snapshot(repo)
    r = merge(repo, "b")
    assert not r.ok and "could not say whether an earlier merge" in r.err
    assert snapshot(repo) == before
    monkeypatch.setattr(W, "git", real)
    taken_up(repo)


def test_a_merge_that_cannot_be_recorded_does_not_start(tmp_path, monkeypatch):
    repo = dirty_repo(tmp_path)
    before = snapshot(repo)
    real = RFS.atomic_write

    def full(path, *a, **kw):
        if Path(path).name == LEFT.RECORD:
            raise OSError(28, "No space left on device")
        return real(path, *a, **kw)

    monkeypatch.setattr(RFS, "atomic_write", full)
    r = merge(repo)
    assert not r.ok and not r.attempted and "No space left" in r.err
    assert snapshot(repo) == before


def test_a_squash_with_nothing_new_leaves_no_merge_open(tmp_path):
    """The branch's content is on the target already: the staged merge has nothing to commit, and
    its MERGE_HEAD used to stay, so every later merge was refused as somebody else's."""
    repo = dirty_repo(tmp_path)
    assert merge(repo, merge_strategy="squash").ok
    assert merge(repo, merge_strategy="squash").ok
    assert not (repo / ".git" / "MERGE_HEAD").exists()
    assert merge(repo, "b", merge_strategy="squash").ok


def capture(repo: Path, path: str, body: str | None, marker: bytes) -> Path:
    """A put-back's private folder as a killed process leaves it."""
    scratch = repo / ".ddflow-put-back-x1"
    (scratch / "payload").mkdir(parents=True)
    (scratch / ".gitignore").write_text("*\n")
    (scratch / "CAPTURE").write_bytes(marker)
    if body is not None:
        (scratch / "payload" / path).write_text(body)
    return scratch


@pytest.mark.parametrize("marker", ["_CAPTURE_PENDING_FORMAT", "_CAPTURE_FORMAT"])
def test_a_file_a_killed_put_back_had_captured_returns_to_its_place(tmp_path, marker):
    repo = dirty_repo(tmp_path)
    killed(repo)
    (repo / "code.py").unlink()
    scratch = capture(repo, "code.py", "changed by the item\n", getattr(RB, marker))
    taken_up(repo)
    assert not scratch.exists()


def test_a_put_back_killed_between_the_index_and_the_file_is_finished(tmp_path):
    repo = dirty_repo(tmp_path)
    killed(repo)
    (repo / "code.py").unlink()
    run(repo, "restore", "--staged", "--", "code.py")  # its index entry was already back
    capture(repo, "code.py", "changed by the item\n", RB._CAPTURE_FORMAT)
    taken_up(repo)


def test_a_capture_that_holds_somebodys_edit_is_kept(tmp_path):
    repo = dirty_repo(tmp_path)
    killed(repo)
    scratch = capture(repo, "code.py", "somebody's edit\n", RB._CAPTURE_FORMAT)
    merge(repo, "b")
    assert (scratch / "payload" / "code.py").read_text() == "somebody's edit\n"


def _killed_into_develop(repo: str) -> None:
    fault_at_merge = W.git

    def git(tree, *a, **kw):
        if a[:1] == ("merge",):
            os._exit(9)
        return fault_at_merge(tree, *a, **kw)

    W.git = git
    W.merge_into(Path(repo), Config(), "develop", "a", message="merge a")


def test_the_temporary_worktree_of_a_killed_merge_blocks_no_later_one(tmp_path):
    repo = dirty_repo(tmp_path)
    run(repo, "branch", "develop", "main")
    p = mp.get_context("spawn").Process(target=_killed_into_develop, args=(str(repo),))
    p.start()
    p.join(120)
    assert p.exitcode == 9
    assert "[develop]" in run(repo, "worktree", "list"), "the killed merge left its worktree"
    r = W.merge_into(repo, Config(), "develop", "a", message="merge a")
    assert r.ok, r.err
    assert run(repo, "show", "develop:a_0.py") == "a 0"
    assert "[develop]" not in run(repo, "worktree", "list")


def test_a_worktree_somebody_works_in_is_never_cleared_for_a_merge(tmp_path):
    repo = dirty_repo(tmp_path)
    run(repo, "branch", "develop", "main")
    theirs = tmp_path / "theirs"
    run(repo, "worktree", "add", "-q", str(theirs), "develop")
    r = W.merge_into(repo, Config(), "develop", "a", message="merge a")
    assert not r.ok and "is checked out in the worktree" in r.err
    assert theirs.is_dir()


def test_the_temporary_worktree_is_kept_while_its_git_runs_or_somebody_edits_it(
    tmp_path, monkeypatch
):
    repo = dirty_repo(tmp_path)
    run(repo, "branch", "develop", "main")
    left = repo / ".ddflow" / "worktrees" / ".merge-develop-x1"
    run(repo, "worktree", "add", "-q", str(left), "develop")
    LEFT.begin(left, "0" * 32, "a", run(repo, "rev-parse", "develop"))
    alive = procscan.ProcInfo(4242, 1, "git", ("git", "merge", "0" * 32), 0)
    table = {"available": lambda self: True, "snapshot": lambda self: [alive]}
    monkeypatch.setattr(procscan, "DEFAULT", type("Table", (), table)())
    r = W.merge_into(repo, Config(), "develop", "a", message="m")
    assert not r.ok and "still finishing" in r.err and left.is_dir()
    monkeypatch.undo()
    (left / "notes.md").unlink()  # a deletion the merge does not make is somebody's change
    r = W.merge_into(repo, Config(), "develop", "a", message="m")
    assert not r.ok and "holds changes" in r.err
    (left / "code.py").write_text("resolved by a person\n")
    r = W.merge_into(repo, Config(), "develop", "a", message="m")
    assert not r.ok and "holds changes" in r.err
    assert (left / "code.py").read_text() == "resolved by a person\n"


@pytest.mark.parametrize("left", ["staged", "on disk only", "nothing that shows"])
@pytest.mark.parametrize("body", ["", "{", "[]", '{"token": "x"}'])
def test_a_damaged_record_is_kept_and_named_and_nothing_is_touched(tmp_path, left, body):
    repo = dirty_repo(tmp_path)
    if left == "staged":
        killed(repo)
    if left == "on disk only":
        (repo / "code.py").write_text("changed by the item\n")
    record = repo / ".git" / LEFT.RECORD
    record.write_text(body)
    before = snapshot(repo)
    r = merge(repo, "b")
    assert not r.ok and not r.attempted and f"delete {record}" in r.err
    assert snapshot(repo) == before and record.exists()


def test_an_ancestry_git_cannot_answer_is_not_a_landing(tmp_path, monkeypatch):
    from ddflow.infra.worktree import _mergeattempt as MA

    repo = dirty_repo(tmp_path)
    start = run(repo, "rev-parse", "HEAD")
    real = W.git
    monkeypatch.setattr(
        W, "git", lambda t, *a, **k: TIMED_OUT if a[-1] == "HEAD" else real(t, *a, **k)
    )
    refused = MA._recorded_without_files(repo, "a", start)
    assert refused is not None and not refused.ok and "could not say" in refused.err


@pytest.mark.parametrize("then", ["nothing", "a peer commits on top", "git cannot say"])
def test_an_event_commit_whose_ref_moved_before_the_timeout_is_made(tmp_path, monkeypatch, then):
    from ddflow.services import eventcommit as EC

    repo = dirty_repo(tmp_path)
    real, made = W.git, []

    def git(tree, *a, **kw):
        if then == "git cannot say" and made and a[:1] == ("merge-base",):
            return TIMED_OUT
        r = real(tree, *a, **kw)
        if a[:1] != ("update-ref",):
            return r
        made.append(run(repo, "rev-parse", "HEAD"))
        if then == "a peer commits on top":
            run(repo, "commit", "-qm", "peer", "--allow-empty")
        return TIMED_OUT

    monkeypatch.setattr(W, "git", git)
    sha, note = EC.commit_shards(repo, "door")
    assert len(made) == 1, "it is never made twice"
    if then == "git cannot say":
        assert sha == "" and "did not say whether it was made" in note and made[0][:12] in note
        return
    assert sha == run(repo, "rev-parse", "HEAD") and note == ""
    assert run(repo, "diff", "--cached", "--name-only") == ""


def test_a_record_that_cannot_be_read_a_second_time_is_kept(tmp_path, monkeypatch):
    repo = dirty_repo(tmp_path)
    killed(repo)
    (repo / "code.py").write_text("somebody's edit\n")  # so the put-back reports a problem
    real, reads = RFS.read_regular_file_nofollow, []

    def once(path):
        if Path(path).name == LEFT.RECORD:
            reads.append(1)
            if len(reads) > 1:
                return None
        return real(path)

    monkeypatch.setattr(RFS, "read_regular_file_nofollow", once)
    assert "code.py" in LEFT.recover(repo) and len(reads) > 1
    monkeypatch.undo()
    assert LEFT.recorded(repo) is not None


def test_whether_a_merge_is_open_is_unknown_when_git_gives_no_answer(tmp_path, monkeypatch):
    repo = dirty_repo(tmp_path)
    assert W.merging(repo) is False
    monkeypatch.setattr(W, "git", lambda *a, **k: TIMED_OUT)
    assert W.merging(repo) is None


@pytest.mark.parametrize(
    ("argv", "waits"),
    [
        (("git", "-C", "REPO", "update-ref", "HEAD", "x", "y"), True),
        (("git", "-C", "REPO", "restore", "--staged", "code.py"), True),
        (("git", "-C", "REPO", "add", "-N", "--", "new.py"), True),
        (("git", "-C", "REPO", "status"), False),
        (("git", "-C", "/elsewhere", "update-ref", "HEAD", "x", "y"), False),
        (("vim", "-C", "REPO", "merge"), False),
    ],
)
def test_the_last_git_of_a_killed_ddflow_is_waited_out(tmp_path, monkeypatch, argv, waits):
    repo = dirty_repo(tmp_path)
    killed(repo)
    row = procscan.ProcInfo(
        4242, 1, argv[0], tuple(str(repo) if a == "REPO" else a for a in argv), 0
    )
    table = {"available": lambda self: True, "snapshot": lambda self: [row]}
    monkeypatch.setattr(procscan, "DEFAULT", type("Table", (), table)())
    before = snapshot(repo)
    r = merge(repo, "b")
    assert r.ok is not waits
    if waits:
        assert "4242" in r.err and snapshot(repo) == before


def test_a_temporary_worktree_whose_checkout_never_finished_is_removed(tmp_path):
    repo = dirty_repo(tmp_path)
    run(repo, "branch", "develop", "main")
    left = repo / ".ddflow" / "worktrees" / ".merge-develop-x1"
    run(repo, "worktree", "add", "-q", str(left), "develop")
    (left / "code.py").unlink()  # killed while git wrote the files; no merge was begun
    r = W.merge_into(repo, Config(), "develop", "a", message="m")
    assert r.ok, r.err


@pytest.mark.parametrize("fails", [1, 1000])
def test_a_busy_index_after_an_event_commit_is_waited_for_and_never_silent(
    tmp_path, monkeypatch, fails
):
    """The index would stage the removal of the lines just committed."""
    from ddflow.services import eventcommit as EC

    repo = dirty_repo(tmp_path)
    monkeypatch.setattr(EC, "_INDEX_PAUSE_S", 0.0)
    real, tried = W.git, []

    def git(tree, *a, **kw):
        if a[:1] == ("reset",):
            tried.append(1)
            if len(tried) <= fails:
                return G.GitResult(128, "", "fatal: Unable to create 'index.lock': File exists.")
        return real(tree, *a, **kw)

    monkeypatch.setattr(W, "git", git)
    sha, note = EC.commit_shards(repo, "door")
    assert sha == run(repo, "rev-parse", "HEAD")
    if fails == 1:
        assert note == "" and run(repo, "diff", "--cached", "--name-only") == ""
    else:
        assert "the index still holds" in note and "reset -q" in note


@pytest.mark.parametrize("bound", ["NaN", "Infinity", "-1", "1" + "0" * 400])
def test_a_record_without_a_usable_bound_is_a_damaged_one(tmp_path, monkeypatch, bound):
    repo = dirty_repo(tmp_path)
    killed(repo)
    record = repo / ".git" / LEFT.RECORD
    good = f'"longest_s": {LEFT.recorded(repo).longest_s}'
    record.write_text(record.read_text().replace(good, f'"longest_s": {bound}'))
    table = {"available": lambda self: False, "snapshot": lambda self: []}
    monkeypatch.setattr(procscan, "DEFAULT", type("Table", (), table)())
    assert "cannot be read" in LEFT.recover(repo) and record.exists()


@pytest.mark.parametrize(
    ("tries", "pause", "at_least"),
    [
        (4, 0.25, 1500.0),
        (4, 100.0, 1500.0 + 700.0),
        (0, 1.0, 600.0),
        (5000, 1.0, 1e9),
        (3, float("inf"), 1e9),
    ],
)
def test_the_bound_covers_every_try_and_every_pause_and_stays_a_number(tries, pause, at_least):
    from ddflow.infra.worktree import _mergeattempt as MA

    cfg = Config()
    cfg.worktree.stash_retries, cfg.worktree.stash_retry_pause_s = tries, pause
    assert at_least <= MA._longest(cfg) < float("inf")


def test_a_captured_file_that_cannot_be_returned_keeps_the_attempt_open(tmp_path, monkeypatch):
    from ddflow.infra.worktree import _mergeroll_recovery as RR

    repo = dirty_repo(tmp_path)
    killed(repo)
    run(repo, "restore", "--staged", "--worktree", "--", "code.py", "gone.py", "a_*.py")
    (repo / "code.py").unlink()  # its index entry is back and the file is in the capture only
    capture(repo, "code.py", "changed by the item\n", RB._CAPTURE_FORMAT)

    def denied(*_a):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(RR, "link_file_exclusive", denied)
    r = merge(repo, "b")
    assert not r.ok and "code.py" in r.err
    assert LEFT.recorded(repo) is not None and (repo / ".git" / "MERGE_MSG").exists()
    monkeypatch.undo()
    taken_up(repo)


@pytest.mark.parametrize("strategy", ["no-ff", "squash", "ff-only"])
def test_a_source_that_does_not_exist_is_refused_and_blocks_nothing(tmp_path, strategy):
    repo = dirty_repo(tmp_path)
    before = snapshot(repo)
    r = merge(repo, "no-such-branch", merge_strategy=strategy)
    assert not r.ok and "no-such-branch" in r.err
    assert snapshot(repo) == before and not (repo / ".git" / LEFT.RECORD).exists()
    assert merge(repo, "a", merge_strategy=strategy).ok


@pytest.mark.parametrize("strategy", ["no-ff", "squash", "ff-only"])
@pytest.mark.parametrize("end", ["lands", "conflicts", "is refused by a hook", "is there already"])
def test_every_ordinary_end_of_a_merge_leaves_no_record(tmp_path, strategy, end):
    """A record that stays without need stops every later merge."""
    repo = dirty_repo(tmp_path)
    if end == "conflicts":
        (repo / "code.py").write_text("main's own\n")
        run(repo, "commit", "-qm", "main moves", "--", "code.py")
    if end == "is refused by a hook":
        if strategy == "ff-only":
            pytest.skip("a fast-forward makes no commit, so git runs no such hook")
        hook(repo, "commit-msg", "exit 1\n")
    r = merge(repo, merge_strategy=strategy)
    if end == "is there already":
        r = merge(repo, merge_strategy=strategy)
    assert r.ok is (end in ("lands", "is there already")), r.err
    assert not (repo / ".git" / LEFT.RECORD).exists()
    assert not (repo / ".git" / "MERGE_HEAD").exists()


@pytest.mark.parametrize(("code", "starts"), [(128, False), (129, True)])
def test_only_a_git_too_old_to_foresee_the_merge_starts_it_unforeseen(
    tmp_path, monkeypatch, code, starts
):
    """Any other failure is a fault of now: begun all the same, the merge could not be undone."""
    repo = dirty_repo(tmp_path)
    before = snapshot(repo)
    real = W.git
    monkeypatch.setattr(
        W,
        "git",
        lambda t, *a, **k: (
            G.GitResult(code, "", "fatal: no") if a[0] == "merge-tree" else real(t, *a, **k)
        ),
    )
    r = merge(repo)
    assert r.ok is starts, r.err
    if not starts:
        assert not r.attempted and "could not work the merge out" in r.err
        assert snapshot(repo) == before


@pytest.mark.parametrize("busy", [20, 10_000])
def test_evidence_that_landed_is_not_called_uncommitted_over_a_busy_index(
    tmp_path, monkeypatch, busy
):
    from ddflow.services import eventcommit as EC

    repo = dirty_repo(tmp_path)
    monkeypatch.setattr(EC, "_INDEX_PAUSE_S", 0.0)
    digest = "ab" * 32
    blob = repo / ".ddflow" / "blobs" / digest[:2] / f"{digest}.json"
    blob.parent.mkdir(parents=True)
    blob.write_text("{}")
    with (repo / ".ddflow" / "events" / "x.jsonl").open("a") as f:
        f.write(f'{{"e": {{"$blob": "sha256:{digest}"}}}}\n')
    real, tried = W.git, []

    def git(tree, *a, **kw):
        if a[:1] == ("reset",):
            tried.append(1)
            if len(tried) <= busy:
                return G.GitResult(128, "", "fatal: Unable to create 'index.lock': File exists.")
        return real(tree, *a, **kw)

    monkeypatch.setattr(W, "git", git)
    sha, note = EC.commit_shards(repo, "door", only=frozenset({"x.jsonl"}))
    assert sha and "not committed" not in note
    on_main = run(repo, "ls-tree", "-r", "--name-only", "main")
    assert f"{digest}.json" in on_main and digest in run(
        repo, "show", "main:.ddflow/events/x.jsonl"
    )
    if busy == 20:
        assert note == "" and run(repo, "diff", "--cached", "--name-only") == ""
    else:
        assert "the index still holds" in note


def test_an_index_behind_landed_evidence_is_said_also_when_the_shards_then_fail(
    tmp_path, monkeypatch
):
    from ddflow.services import eventcommit as EC

    repo = dirty_repo(tmp_path)
    monkeypatch.setattr(EC, "_INDEX_PAUSE_S", 0.0)
    digest = "ab" * 32
    blob = repo / ".ddflow" / "blobs" / digest[:2] / f"{digest}.json"
    blob.parent.mkdir(parents=True)
    blob.write_text("{}")
    with (repo / ".ddflow" / "events" / "x.jsonl").open("a") as f:
        f.write(f'{{"e": {{"$blob": "sha256:{digest}"}}}}\n')
    real, trees = W.git, []

    def git(tree, *a, **kw):
        if a[:1] == ("reset",):
            return G.GitResult(128, "", "fatal: Unable to create 'index.lock': File exists.")
        if a[:1] == ("write-tree",):
            trees.append(1)
            if len(trees) == 2:  # the evidence has landed; now the shards' own commit fails
                return G.GitResult(128, "", "fatal: no tree")
        return real(tree, *a, **kw)

    monkeypatch.setattr(W, "git", git)
    sha, note = EC.commit_shards(repo, "door", only=frozenset({"x.jsonl"}))
    assert sha == "" and "event log not committed" in note
    assert "the index still holds" in note and "reset -q" in note
    assert f"{digest}.json" in run(repo, "ls-tree", "-r", "--name-only", "main")


@pytest.mark.parametrize(
    ("field", "value"),
    [("before", "a_0.py"), ("before", []), ("start", "0" * 40), ("name", "b"), ("squash_msg", [1])],
)
def test_a_record_changed_in_any_field_is_a_damaged_one(tmp_path, field, value):
    """`before` lists what was somebody's already; changed, their file would count as the merge's."""
    repo = dirty_repo(tmp_path)
    (repo / "a_0.py").write_text("a 0\n")  # somebody's own, equal to what the item brings
    LEFT.begin(repo, "0" * 32, "a", run(repo, "rev-parse", "HEAD"))
    record = repo / ".git" / LEFT.RECORD
    row = json.loads(record.read_text())
    assert row["before"] == ["a_0.py"] and LEFT.recorded(repo) is not None
    record.write_text(json.dumps({**row, field: value}))
    before = snapshot(repo)
    assert "cannot be read" in LEFT.recover(repo)
    assert snapshot(repo) == before and record.exists()
