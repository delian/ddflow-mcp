"""A merge that fails part way leaves the primary checkout exactly as it was, and a retry works.

Every step of `git merge` is made to fail in a scratch repository, by hooks and locks git itself
meets, with somebody else's uncommitted work lying in the checkout. (B5fba98f087, Ba68c118d9d)
"""

from __future__ import annotations

import json
import multiprocessing as mp
import os
import subprocess
from pathlib import Path

import pytest
from test_merge_two_at_once import EVENTS, hook, landed, make_repo, run

from ddflow.adapters import procscan
from ddflow.config import Config
from ddflow.infra import git as G
from ddflow.infra import worktree as W
from ddflow.infra.worktree import _mergeleft as LEFT
from ddflow.services import eventcommit as EC


def snapshot(repo: Path) -> tuple:
    """The index entry by entry, every file's bytes and mode, and the open-merge markers. Not
    HEAD: another lane may commit meanwhile, and that commit is to stay."""
    files = {}
    for path in sorted(repo.rglob("*")):
        rel = path.relative_to(repo)
        if rel.parts[0] != ".git" and path.is_file():
            files[str(rel)] = (path.read_bytes(), path.stat().st_mode)
    markers = [n for n in ("MERGE_HEAD", "MERGE_MSG", "MERGE_MODE") if (repo / ".git" / n).exists()]
    return run(repo, "ls-files", "-s"), files, markers


def dirty_repo(tmp_path: Path) -> Path:
    """A primary with a modified file, an untracked one and a new event shard of others."""
    repo = make_repo(tmp_path)
    (repo / "notes.md").write_text("somebody is writing here\n")
    (repo / "draft.txt").write_text("untracked draft\n")
    (repo / EVENTS / "peer.jsonl").write_text('{"peer": 1}\n')
    return repo


def merge(repo: Path, name: str = "a", **knobs) -> G.GitResult:
    cfg = Config()
    cfg.worktree.stash_retry_pause_s = 0.0
    for key, value in knobs.items():
        setattr(cfg.worktree, key, value)
    return W.merge_into(repo, cfg, "main", name, message=f"merge {name}")


#: What another process does to the merge state while the commit-msg hook runs.
DELETES = {
    "message": 'rm -f "$G/MERGE_MSG"',
    "head and message": 'rm -f "$G/MERGE_HEAD" "$G/MERGE_MSG" "$G/MERGE_MODE"',
    "head and message, and commits": (
        'rm -f "$G/MERGE_HEAD" "$G/MERGE_MSG" "$G/MERGE_MODE"\n'
        "unset GIT_INDEX_FILE GIT_DIR GIT_WORK_TREE GIT_PREFIX\n"
        'export GIT_INDEX_FILE="$G/priv"\n'
        'git -C "$G/.." read-tree HEAD && c=$(git -C "$G/.." commit-tree -p HEAD -m peer HEAD^{tree})'
        ' && git -C "$G/.." update-ref HEAD $c; rm -f "$G/priv"'
    ),
}
FAILS = {
    "pre-merge-commit hook refuses": ("pre-merge-commit", "exit 1"),
    "prepare-commit-msg hook refuses": ("prepare-commit-msg", "exit 1"),
    "commit-msg hook refuses": ("commit-msg", "exit 1"),
    **{f"another process deletes the {k}": ("commit-msg", v) for k, v in DELETES.items()},
}


#: A squash is staged without a commit, so git runs no pre-merge-commit hook for it, and its
#: one-parent commit needs none of the merge state another process may delete.
SQUASH_FAILS = [
    "prepare-commit-msg hook refuses",
    "commit-msg hook refuses",
    "another process deletes the head and message, and commits",
]


@pytest.mark.parametrize(
    ("step", "strategy"),
    [*((step, "no-ff") for step in FAILS), *((step, "squash") for step in SQUASH_FAILS)],
)
def test_a_failure_at_any_step_changes_nothing_and_a_retry_lands(tmp_path, step, strategy):
    repo = dirty_repo(tmp_path)
    name, body = FAILS[step]
    ran = repo / ".git" / "injected"
    path = hook(repo, name, f'G="{repo}/.git"\ntouch "{ran}"\n{body}\n')
    before = snapshot(repo)
    r = merge(repo, merge_strategy=strategy)
    assert ran.exists(), "the failure was never injected"
    assert not r.ok
    assert snapshot(repo) == before, r.err
    path.unlink()
    again = merge(repo, merge_strategy=strategy)
    assert again.ok, again.err
    assert run(repo, "show", "main:a_0.py") == "a 0"
    assert G.run(repo, "cat-file", "-e", "main:gone.py").code != 0
    assert (repo / "notes.md").read_text() == "somebody is writing here\n"
    assert (repo / "draft.txt").read_text() == "untracked draft\n"
    assert run(repo, "diff", "--cached", "--name-only") == ""


@pytest.mark.parametrize("what", DELETES)
def test_state_deleted_once_is_put_back_and_the_merge_lands_by_itself(tmp_path, what):
    repo = dirty_repo(tmp_path)
    once = repo / ".git" / "once"
    hook(
        repo,
        "commit-msg",
        f'G="{repo}/.git"\n[ -f "{once}" ] && exit 0\ntouch "{once}"\n{DELETES[what]}\n',
    )
    r = merge(repo)
    assert once.exists(), "the injected failure never ran"
    assert r.ok, r.err
    assert landed(repo, "a")
    assert run(repo, "diff", "--cached", "--name-only") == ""


@pytest.mark.parametrize("lock", ["index.lock", "refs/heads/main.lock"])
def test_a_lock_git_never_gets_changes_nothing_and_a_retry_lands(tmp_path, lock):
    repo = dirty_repo(tmp_path)
    held = repo / ".git" / lock
    before = snapshot(repo)
    held.write_text("")
    r = merge(repo)
    held.unlink()
    assert not r.ok
    assert snapshot(repo) == before, r.err
    assert merge(repo).ok and landed(repo, "a")


def test_a_conflict_whose_markers_were_deleted_is_put_back_too(tmp_path, monkeypatch):
    repo = dirty_repo(tmp_path)
    (repo / "code.py").write_text("main's own change\n")
    run(repo, "commit", "-qm", "main moves", "--", "code.py")
    before = snapshot(repo)
    real = W.git

    def git(tree, *args, **kw):
        r = real(tree, *args, **kw)
        if args[:1] == ("merge",):
            for name in ("MERGE_HEAD", "MERGE_MSG", "MERGE_MODE"):
                (repo / ".git" / name).unlink(missing_ok=True)
        return r

    monkeypatch.setattr(W, "git", git)
    r = merge(repo)
    assert not r.ok
    assert snapshot(repo) == before, r.err


def test_files_written_but_never_staged_are_put_back(tmp_path, monkeypatch):
    """git stopped between writing the files and publishing its index (a full disk, a timeout)."""
    repo = dirty_repo(tmp_path)
    before = snapshot(repo)
    real, stops = W.git, []

    def git(tree, *args, **kw):
        if args[:1] == ("merge",) and not stops:
            stops.append(1)
            (repo / "code.py").write_text("changed by the item\n")
            (repo / "a_0.py").write_text("a 0\n")
            (repo / "gone.py").unlink()
            return G.GitResult(128, "", "fatal: unable to write .git/index")
        return real(tree, *args, **kw)

    monkeypatch.setattr(W, "git", git)
    r = merge(repo)
    assert not r.ok and "were put back" in r.err, r.err
    assert snapshot(repo) == before
    assert merge(repo).ok and landed(repo, "a")


def test_an_edit_made_during_the_merge_is_kept_and_named(tmp_path):
    repo = dirty_repo(tmp_path)
    hook(
        repo,
        "commit-msg",
        f'G="{repo}/.git"\necho "somebody\'s edit" > "{repo}/code.py"\n{DELETES["head and message"]}\n',
    )
    r = merge(repo)
    assert not r.ok and "code.py" in r.err
    assert (repo / "code.py").read_text() == "somebody's edit\n"
    assert not (repo / "a_0.py").exists(), "the untouched files of the merge are put back"


@pytest.mark.parametrize("holds", ["none of its files", "one of its files"])
@pytest.mark.parametrize("window", ["the first attempt", "only its retry"])
def test_a_commit_that_swallows_the_merge_is_named_and_never_taken_for_it(tmp_path, window, holds):
    """The commit takes the item as a parent without its files: git would then answer
    "Already up to date", and the item's work would be lost while recorded as merged."""
    repo = dirty_repo(tmp_path)
    first = repo / ".git" / "first"
    lose = f'[ -f "{first}" ] || {{ touch "{first}"; G="{repo}/.git"; {DELETES["message"]}; exit 0; }}\n'
    hook(
        repo,
        "commit-msg",
        (lose if window == "only its retry" else "")
        + "unset GIT_INDEX_FILE GIT_DIR GIT_WORK_TREE GIT_PREFIX GIT_EDITOR\n"
        f'export GIT_INDEX_FILE="{repo}/.git/priv"\ncd "{repo}"\n'
        "git read-tree HEAD\n"
        + ("git update-index --add a_0.py\n" if holds == "one of its files" else "")
        + "git commit -q --no-verify --allow-empty -m events\n",
    )
    r = merge(repo)
    assert not r.ok and not r.attempted
    count = 7 if holds == "one of its files" else 8  # six new files, one changed, one deleted
    assert f"without {count} of its files" in r.err and "a_1.py" in r.err, r.err
    assert run(repo, "diff", "--cached", "--name-only") == ""


@pytest.mark.parametrize("step", ["commit-tree", "update-ref"])
def test_an_event_commit_never_takes_a_merge_begun_by_hand_as_its_own(tmp_path, monkeypatch, step):
    """The merge opens after the last look for one: the event-log commit still has one parent
    and leaves the merge, its files and its markers to whoever began it."""
    repo = dirty_repo(tmp_path)
    real, begun = W.git, []

    def git(tree, *args, **kw):
        if args[:1] == (step,) and not begun:
            begun.append(1)
            run(repo, "merge", "--no-ff", "--no-commit", "b")
        return real(tree, *args, **kw)

    monkeypatch.setattr(W, "git", git)
    sha, note = EC.commit_shards(repo, "door")
    assert sha and begun, note
    assert len(run(repo, "log", "-1", "--format=%P", sha).split()) == 1
    assert G.run(repo, "merge-base", "--is-ancestor", "b", "main").code == 1
    assert run(repo, "rev-parse", "MERGE_HEAD") == run(repo, "rev-parse", "b")
    assert (repo / ".git" / "MERGE_MSG").exists()
    run(repo, "commit", "--no-edit", "-q")  # the person concludes their merge
    assert landed(repo, "b")
    lines = run(repo, "show", f"main:{EVENTS}/x.jsonl")
    assert lines == '{"n": 1}\n{"n": 2}', "the merge took the event lines back out"


@pytest.mark.parametrize("step", ["commit-tree", "update-ref", "reset"])
def test_git_refuses_a_merge_by_hand_that_changes_the_shard_being_committed(
    tmp_path, monkeypatch, step
):
    """So the index entries the event door resets are never a merge's own."""
    repo = dirty_repo(tmp_path)
    run(repo, "worktree", "add", "-q", str(tmp_path / "b"), "b")
    (tmp_path / "b" / EVENTS / "x.jsonl").write_text('{"n": 1}\n{"from": "b"}\n')
    run(tmp_path / "b", "commit", "-qam", "b changes the shard")
    real, tried = W.git, []

    def git(tree, *args, **kw):
        if args[:1] == (step,) and not tried:
            tried.append(G.run(repo, "merge", "--no-ff", "--no-commit", "b"))
        return real(tree, *args, **kw)

    monkeypatch.setattr(W, "git", git)
    sha, note = EC.commit_shards(repo, "door")
    assert sha, note
    assert tried and not tried[0].ok and "overwritten by merge" in tried[0].err
    assert not (repo / ".git" / "MERGE_HEAD").exists()
    assert run(repo, "show", f"main:{EVENTS}/x.jsonl") == '{"n": 1}\n{"n": 2}'


def test_when_git_cannot_compare_the_landing_is_refused_not_assumed(tmp_path, monkeypatch):
    from ddflow.infra.worktree import _mergeattempt as MA

    repo = dirty_repo(tmp_path)
    start = run(repo, "rev-parse", "HEAD")
    assert merge(repo).ok
    assert MA._recorded_without_files(repo, "a", start) is None, "it landed whole"
    monkeypatch.setattr(LEFT.RB, "_merge_result", lambda *_: None)
    refused = MA._recorded_without_files(repo, "a", start)
    assert refused is not None and "could not say" in refused.err


def test_a_peer_that_lands_the_same_branch_properly_is_not_called_a_swallow(tmp_path):
    repo = dirty_repo(tmp_path)
    once = repo / ".git" / "once"
    hook(
        repo,
        "commit-msg",
        f'[ -f "{once}" ] && exit 0\ntouch "{once}"\ncd "{repo}"\n'
        "unset GIT_INDEX_FILE GIT_DIR GIT_WORK_TREE GIT_PREFIX\n"
        "t=$(git merge-tree --write-tree HEAD a)\n"
        "c=$(git commit-tree -p HEAD -p a -m peer $t) && git update-ref HEAD $c\n"
        "rm -f .git/MERGE_HEAD .git/MERGE_MSG .git/MERGE_MODE\n",
    )
    r = merge(repo)
    assert once.exists()
    assert r.ok, r.err
    assert landed(repo, "a") and run(repo, "log", "-1", "--format=%s") == "peer"
    assert run(repo, "diff", "--cached", "--name-only") == ""


def test_the_event_door_looks_again_for_a_merge_begun_by_hand(tmp_path, monkeypatch):
    repo = dirty_repo(tmp_path)
    real = EC._private_index

    def begin_by_hand(*a, **kw):
        built = real(*a, **kw)
        run(repo, "merge", "--no-ff", "--no-commit", "b")
        return built

    monkeypatch.setattr(EC, "_private_index", begin_by_hand)
    sha, note = EC.commit_shards(repo, "door")
    assert sha == "" and "a merge is in progress" in note
    assert (repo / ".git" / "MERGE_HEAD").exists(), "the merge by hand is untouched"


# ---- a merge whose process died ------------------------------------------------------------


def _die_after_staging(repo: str, commit: bool) -> None:
    real = W.git

    def git(tree, *args, **kw):
        if args[:1] == ("merge",) and "--quit" not in args:
            staged = [a for a in args if a != "--edit"]
            r = real(tree, *staged[:1], *([] if commit else ["--no-commit"]), *staged[1:], **kw)
            assert r.ok, r.err
            os._exit(9)
        return real(tree, *args, **kw)

    W.git = git
    W.merge_into(Path(repo), Config(), "main", "a", message="merge a")


def killed(repo: Path, commit: bool = False) -> None:
    p = mp.get_context("spawn").Process(target=_die_after_staging, args=(str(repo), commit))
    p.start()
    p.join(60)
    assert p.exitcode == 9


@pytest.mark.parametrize("markers", [True, False])
def test_the_next_merge_puts_back_what_a_killed_one_left(tmp_path, markers):
    repo = dirty_repo(tmp_path)
    killed(repo)
    assert "a_0.py" in run(repo, "diff", "--cached", "--name-only")
    if not markers:
        for name in ("MERGE_HEAD", "MERGE_MSG", "MERGE_MODE"):
            (repo / ".git" / name).unlink(missing_ok=True)
    r = merge(repo, "b")  # another lane's item: the leftovers of `a` must not block it
    assert r.ok, r.err
    assert landed(repo, "b") and not (repo / "a_0.py").exists()
    assert (repo / "notes.md").read_text() == "somebody is writing here\n"
    assert merge(repo, "a").ok and landed(repo, "a")


def test_a_merge_killed_after_its_commit_landed_is_left_landed(tmp_path):
    repo = dirty_repo(tmp_path)
    killed(repo, commit=True)
    assert merge(repo, "b").ok
    assert landed(repo, "a") and landed(repo, "b")


def test_a_put_back_stopped_while_removing_the_markers_is_finished_by_the_next(tmp_path):
    repo = dirty_repo(tmp_path)
    killed(repo)
    run(repo, "restore", "--staged", "--worktree", "--", "code.py", "gone.py", "a_*.py")
    (repo / ".git" / "MERGE_HEAD").unlink()  # every file is back and the first marker is gone
    assert (repo / ".git" / "MERGE_MSG").exists()
    assert LEFT.recover(repo) == ""
    assert not [n for n in ("MERGE_MSG", "MERGE_MODE") if (repo / ".git" / n).exists()]
    assert merge(repo, "b").ok


def test_an_unstaged_file_edited_just_before_it_is_captured_is_kept(tmp_path, monkeypatch):
    """The file is compared once when it is chosen and again once it is captured, byte for byte:
    an edit in between is given back, never replaced by the old content."""
    repo = dirty_repo(tmp_path)
    start = run(repo, "rev-parse", "HEAD")
    attempt = LEFT.begin(repo, "0" * 32, "a", start)
    (repo / "code.py").write_text("changed by the item\n")  # written by git, never staged
    real = LEFT.RB._put_back_one

    def edited_first(tree, path, *a, **kw):
        assert kw["disk_only"]
        (repo / "code.py").write_text("somebody's edit\n")
        return real(tree, path, *a, **kw)

    monkeypatch.setattr(LEFT.RB, "_put_back_one", edited_first)
    done, problems = LEFT.put_back(repo, attempt)
    assert done == [] and "code.py" in problems[0] and "protected" in problems[0], problems
    assert (repo / "code.py").read_text() == "somebody's edit\n"
    assert run(repo, "diff", "--cached", "--name-only") == ""


def test_a_leftover_that_is_not_staged_is_named_once_and_blocks_no_later_merge(tmp_path):
    """Somebody's own untracked file, there before the merge, equals the item's version of it."""
    repo = dirty_repo(tmp_path)
    (repo / "a_0.py").write_text("a 0\n")
    LEFT.begin(repo, "0" * 32, "a", run(repo, "rev-parse", "HEAD"))  # and then its process died
    assert "a_0.py: was already changed before the merge" in LEFT.recover(repo)
    assert LEFT.recover(repo) == "" and (repo / "a_0.py").exists()
    assert merge(repo, "b").ok


def test_an_edited_leftover_is_named_and_not_touched(tmp_path):
    repo = dirty_repo(tmp_path)
    killed(repo)
    (repo / "code.py").write_text("somebody's edit\n")
    r = merge(repo, "b")
    assert not r.ok and not r.attempted and "code.py" in r.err
    assert (repo / "code.py").read_text() == "somebody's edit\n"
    (repo / "code.py").write_text("changed by the item\n")  # the edit is taken back
    assert merge(repo, "b").ok, "the record was kept, so the put-back is tried again"


def process_table(monkeypatch, rows, available=True):
    table = {"available": lambda self: available, "snapshot": lambda self: rows}
    monkeypatch.setattr(procscan, "DEFAULT", type("Table", (), table)())


def test_a_host_without_a_process_table_waits_the_old_git_out(tmp_path, monkeypatch):
    """No process listed is not "it has ended" where processes cannot be listed."""
    repo = dirty_repo(tmp_path)
    killed(repo)
    process_table(monkeypatch, [], available=False)
    before = snapshot(repo)
    r = merge(repo, "b")
    assert not r.ok and not r.attempted and "cannot say" in r.err
    assert snapshot(repo) == before
    record = repo / ".git" / LEFT.RECORD
    long_ago = record.stat().st_mtime - LEFT.recorded(repo).longest_s - 1
    os.utime(record, (long_ago, long_ago))
    assert merge(repo, "b").ok and landed(repo, "b")


def test_an_oversize_record_is_never_read(tmp_path, monkeypatch):
    repo = dirty_repo(tmp_path)
    killed(repo)
    monkeypatch.setattr(LEFT.MP, "_MERGE_MSG_MAX_BYTES", 10)
    monkeypatch.setattr(LEFT.RFS, "read_regular_file_nofollow", lambda _p: pytest.fail("read"))
    assert LEFT.recorded(repo) is None


@pytest.mark.parametrize("token", ["", "abc", "z" * 32])
def test_a_record_with_a_malformed_token_is_unreadable(tmp_path, token):
    """An empty token is in every process's arguments: it must not name one of them."""
    repo = dirty_repo(tmp_path)
    oid = run(repo, "rev-parse", "HEAD")
    row = {"token": token, "start": oid, "source": run(repo, "rev-parse", "a")}
    row |= {"name": "a", "before": [], "squash_msg": None, "longest_s": 600.0}
    (repo / ".git" / LEFT.RECORD).write_text(json.dumps(row))
    assert LEFT.recorded(repo) is None
    assert "cannot be read" in merge(repo).err


def test_a_merge_still_finishing_is_waited_for_not_undone(tmp_path, monkeypatch):
    repo = dirty_repo(tmp_path)
    killed(repo)
    token = LEFT.recorded(repo).token
    alive = procscan.ProcInfo(4242, 1, "git", ("git", "merge", "-m", f"x\n{token}"), 0)
    process_table(monkeypatch, [alive])
    before = snapshot(repo)
    r = merge(repo, "b")
    assert not r.ok and "4242" in r.err and "still finishing" in r.err
    assert snapshot(repo) == before


# ---- leftovers of an older failure, with no record --------------------------------------------


def leftovers(repo: Path) -> None:
    run(repo, "merge", "--no-ff", "--no-commit", "a")
    for name in ("MERGE_HEAD", "MERGE_MSG", "MERGE_MODE"):
        (repo / ".git" / name).unlink(missing_ok=True)


def test_identical_leftovers_are_offered_with_the_command_that_restores_them(tmp_path):
    repo = dirty_repo(tmp_path)
    before = snapshot(repo)
    leftovers(repo)
    left = snapshot(repo)
    r = merge(repo)
    assert not r.ok and not r.attempted
    assert snapshot(repo) == left, "an offer changes nothing"
    assert "byte-identical" in r.err
    command = r.err.split("loses nothing: `")[1].split("`")[0]
    subprocess.run(command, shell=True, check=True)
    assert snapshot(repo) == before
    assert merge(repo).ok and landed(repo, "a")


def test_somebody_elses_staged_file_is_reported_and_not_in_the_offer(tmp_path):
    repo = dirty_repo(tmp_path)
    leftovers(repo)
    (repo / "a_1.py").write_text("edited since\n")
    run(repo, "add", "a_1.py", "draft.txt")
    left = snapshot(repo)
    r = merge(repo)
    assert not r.ok and snapshot(repo) == left
    offered = r.err.split("loses nothing: `")[1].split("`")[0]
    assert "a_1.py" not in offered and "draft.txt" not in offered and "a_0.py" in offered
    assert (
        "1 staged file(s) are of this merge but were changed since" in r.err and "a_1.py" in r.err
    )
    assert "1 staged file(s) are not leftovers of this merge" in r.err and "draft.txt" in r.err


def _behind(repo: Path) -> None:
    """Another lane landed a change and a new file; HEAD and the disk have them, the index has
    neither (Bprimary-index-stale-after-merge). Not a deletion: git's autostash puts that file back
    on disk, and then it may as well be somebody's."""
    old = run(repo, "rev-parse", "HEAD:code.py")
    (repo / "code.py").write_text("base\n# landed\n")
    (repo / "new.py").write_text("landed\n")
    run(repo, "add", "code.py", "new.py")
    run(repo, "commit", "-qm", "another lane landed", "--", "code.py", "new.py")
    run(repo, "update-index", "--cacheinfo", f"100644,{old},code.py")
    run(repo, "rm", "-q", "--cached", "new.py")


def test_an_index_behind_head_is_named_with_the_command_that_brings_it_up(tmp_path):
    """It blocked every merge, and the refusal said to commit those files: that would have taken
    the landed change back."""
    repo = make_repo(tmp_path, items=("a", "b"))
    _behind(repo)
    left = snapshot(repo)
    r = merge(repo, "b")
    assert not r.ok and snapshot(repo) == left, "the refusal changes nothing"
    assert "index is behind HEAD for 2 file(s)" in r.err and "Do NOT commit" in r.err, r.err
    assert "somebody's own work" not in r.err
    command = r.err.split("touches no file: `")[1].split("`")[0]
    assert command.startswith(f"git -C {repo} ")  # it works from any folder
    subprocess.run(command, shell=True, check=True, cwd="/")
    assert run(repo, "diff", "--cached", "--name-only") == ""
    assert snapshot(repo)[1] == left[1], "no file was touched"
    assert merge(repo, "b").ok and landed(repo, "b")
    assert run(repo, "show", "main:code.py") == "base\n# landed"


def test_every_file_of_an_old_index_is_named(tmp_path, monkeypatch):
    repo = make_repo(tmp_path, items=("a", "b"))
    names = [f"m {i}.txt" for i in range(120)]
    for text in ("one", "two"):
        for n in names:
            (repo / n).write_text(f"{text} {n}\n")
        run(repo, "add", *names)
        run(repo, "commit", "-qm", text, "--", *names)
        if text == "one":
            (repo / ".git" / "old").write_bytes((repo / ".git" / "index").read_bytes())
    (repo / ".git" / "old").replace(repo / ".git" / "index")
    monkeypatch.setattr(W._mergebehind, "_PER_CALL", 1000)  # what one command line holds
    assert W._mergebehind.fell_behind(repo, set(names)) == (set(names), set())
    said = W._mergebehind.note(repo, sorted(names))
    commands = said.split("touches no file: `")[1][:-1]
    assert len(commands.split(" && ")) > 2
    assert all(len(c.split(" -- ")[1]) <= 1000 for c in commands.split(" && "))
    subprocess.run(commands, shell=True, check=True)
    assert run(repo, "diff", "--cached", "--name-only") == ""


def test_an_old_index_is_known_through_the_filters_of_a_path(tmp_path):
    """On disk CRLF, in the repository LF: that is HEAD's version all the same."""
    repo = make_repo(tmp_path, items=("a", "b"))
    (repo / ".gitattributes").write_text("*.crlf text eol=crlf\n")
    for text in (b"one\r\n", b"two\r\n"):
        (repo / "x.crlf").write_bytes(text)
        run(repo, "add", ".gitattributes", "x.crlf")
        run(repo, "commit", "-qm", "x", "--", ".gitattributes", "x.crlf")
    assert run(repo, "cat-file", "-s", "HEAD:x.crlf") == "4", "stored with LF"
    old = run(repo, "rev-parse", "HEAD~1:x.crlf")
    run(repo, "update-index", "--cacheinfo", f"100644,{old},x.crlf")
    assert W._mergebehind.fell_behind(repo, {"x.crlf"}) == ({"x.crlf"}, set())


def test_an_old_index_of_a_link_is_known(tmp_path):
    repo = make_repo(tmp_path, items=("a", "b"))
    for target in ("one", "two"):
        (repo / "link").unlink(missing_ok=True)
        (repo / "link").symlink_to(target)
        run(repo, "add", "link")
        run(repo, "commit", "-qm", "link", "--", "link")
    old = run(repo, "rev-parse", "HEAD~1:link")
    run(repo, "update-index", "--cacheinfo", f"120000,{old},link")
    assert W._mergebehind.fell_behind(repo, {"link"}) == ({"link"}, set())


@pytest.mark.parametrize("fails", ["hash-object", "log", "diff"])
def test_files_git_could_not_compare_are_said_to_be_that(tmp_path, monkeypatch, fails):
    repo = make_repo(tmp_path, items=("a", "b"))
    _behind(repo)
    real = W.git

    def git(tree, verb, *args, **kw):
        if verb == fails and ("--raw" in args or fails == "hash-object"):
            return G.GitResult(1, "", "it broke")
        return real(tree, verb, *args, **kw)

    monkeypatch.setattr(W, "git", git)
    r = merge(repo, "b")
    assert "could not be compared with HEAD" in r.err and "code.py" in r.err, r.err
    assert "somebody's own work" not in r.err and "changed since" not in r.err


def test_a_version_only_a_merge_made_is_a_committed_one(tmp_path):
    """Two conflicts on one line, each resolved in its merge commit; the index is at the first."""
    repo = make_repo(tmp_path, items=("a", "b"))
    seen = []
    for n in ("1", "2"):
        base = run(repo, "rev-parse", "HEAD")
        (repo / "code.py").write_text(f"mine {n}\n")
        run(repo, "commit", "-qm", f"mine {n}", "--", "code.py")
        blob = G.run(repo, "hash-object", "-w", "--stdin", input=f"theirs {n}\n").out
        index = {"env": {**os.environ, "GIT_INDEX_FILE": str(repo / ".git" / "side")}}
        G.run(repo, "read-tree", base, **index)
        G.run(repo, "update-index", "--cacheinfo", f"100644,{blob},code.py", **index)
        side = run(
            repo, "commit-tree", "-p", base, "-m", "theirs", G.run(repo, "write-tree", **index).out
        )
        assert not G.run(repo, "merge", "--no-ff", "-m", "both", side).ok
        (repo / "code.py").write_text(f"resolved {n}\n")
        run(repo, "add", "code.py")
        run(repo, "commit", "-qm", f"both {n}", "--no-edit")
        seen.append(run(repo, "rev-parse", "HEAD:code.py"))
    run(repo, "update-index", "--cacheinfo", f"100644,{seen[0]},code.py")
    assert W._mergebehind.fell_behind(repo, {"code.py"}) == ({"code.py"}, set())
    assert W._mergebehind.fell_behind(repo, {"notes.md"}) == (set(), set()), "only what was asked"


def test_a_link_to_nowhere_is_a_file_that_is_there(tmp_path):
    repo = make_repo(tmp_path, items=("a", "b"))
    old = run(repo, "rev-parse", "HEAD:gone.py")
    run(repo, "rm", "-q", "gone.py")
    run(repo, "commit", "-qm", "gone", "--", "gone.py")
    run(repo, "update-index", "--add", "--cacheinfo", f"100644,{old},gone.py")
    assert W._mergebehind.fell_behind(repo, {"gone.py"}) == ({"gone.py"}, set())
    (repo / "gone.py").symlink_to("nowhere")
    assert W._mergebehind.fell_behind(repo, {"gone.py"}) == (set(), set())


def test_a_version_that_is_only_staged_is_not_called_an_old_index(tmp_path):
    """The file on disk is HEAD's, but what is staged was never committed: it is the only copy."""
    repo = make_repo(tmp_path, items=("a", "b"))
    kept = (repo / "code.py").read_bytes()
    (repo / "code.py").write_text("staged, then put back on disk\n")
    run(repo, "add", "code.py")
    (repo / "code.py").write_bytes(kept)
    r = merge(repo, "b")
    assert not r.ok and "behind HEAD" not in r.err
    assert "somebody's own work" in r.err and "code.py" in r.err


@pytest.mark.parametrize("content", ["HEAD's", "an older one"])
def test_a_staged_executable_bit_is_not_called_an_old_index(tmp_path, content):
    """Its content is a committed one; the mode is not, and the repair would drop it."""
    repo = make_repo(tmp_path, items=("a", "b"))  # `a` changes code.py too
    old = run(repo, "rev-parse", "HEAD:code.py")
    if content == "an older one":
        (repo / "code.py").write_text("landed\n")
        run(repo, "commit", "-qm", "landed", "--", "code.py")
    run(repo, "update-index", "--cacheinfo", f"100755,{old},code.py")
    assert W._mergebehind.fell_behind(repo, {"code.py"}) == (set(), set())
    r = merge(repo, "a")
    assert not r.ok and "behind HEAD" not in r.err, r.err
    assert "code.py" in r.err and run(repo, "ls-files", "-s", "code.py").startswith("100755")
