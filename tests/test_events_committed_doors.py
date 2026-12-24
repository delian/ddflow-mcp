"""Event shards are also committed at merge and stop; half-written ones are skipped."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest
from conftest import run_cli
from helpers import git as _git

from ddflow.services import eventcommit as EC


def _project(repo):
    assert run_cli(repo, "init")[0] == 0
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "adopt")
    assert run_cli(repo, "task", "add", "T1", "--title", "t", "--globs", "a.py")[0] == 0


def test_stop_commits_the_shards(repo):
    from ddflow.api import knowledge as K

    _project(repo)
    assert EC.uncommitted_shards(repo)
    out = K.session_end(repo, "s1")
    assert "events_committed" in out.data
    assert EC.uncommitted_shards(repo) == []


def test_merge_commits_the_shards(repo):
    import json

    _project(repo)
    (repo / "a.py").write_text("x = 0\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "base")
    code, out, err = run_cli(repo, "--json", "claim", "T1")
    assert code == 0, out + err
    wt = Path(json.loads(out)["worktree"])
    (wt / "a.py").write_text("x = 1\n")
    _git(wt, "commit", "-qam", "work")
    code, out, err = run_cli(repo, "merge", "T1")
    assert code == 0, out + err
    assert EC.uncommitted_shards(repo) == [], out
    assert _git(repo, "log", "-1", "--format=%s") == "events: merge T1"


def test_a_door_left_out_commits_nothing(repo):
    _project(repo)
    assert run_cli(repo, "config", "log.commit_events_at", "merge")[0] == 0
    _git(repo, "commit", "-qam", "config")
    assert run_cli(repo, "complete", "T1", "--force")[0] == 0
    assert EC.uncommitted_shards(repo)


def test_a_half_written_shard_is_skipped_not_committed(repo):
    _project(repo)
    half = repo / ".ddflow" / "events" / "live-writer.jsonl"
    half.write_text('{"a": 1}\n{"b": ')
    sha, note = EC.commit_shards(repo, "x")
    assert sha and "live-writer.jsonl" in note
    files = _git(repo, "show", "--name-only", "--format=", "HEAD").splitlines()
    assert files and ".ddflow/events/live-writer.jsonl" not in files
    assert all(f.startswith(".ddflow/events/") for f in files)
    assert EC.uncommitted_shards(repo) == [".ddflow/events/live-writer.jsonl"]


def test_a_message_template_is_used(repo):
    _project(repo)
    assert run_cli(repo, "config", "log.commit_events_message", "ev {reason}")[0] == 0
    _git(repo, "commit", "-qam", "config")
    assert run_cli(repo, "complete", "T1", "--force")[0] == 0
    assert _git(repo, "log", "-1", "--format=%s") == "ev complete T1"


def test_a_failing_hook_does_not_fail_the_operation(repo):
    from ddflow.api import lifecycle as LC

    _project(repo)
    hook = repo / ".git" / "hooks" / "pre-commit"
    hook.write_text("#!/bin/sh\nexit 1\n")
    hook.chmod(0o755)
    out = LC.complete(repo, "T1", force=True)
    # the events-only commit skips the hook (--no-verify), so the shards commit and the
    # operation succeeds either way (bug B-events-commit-races-shared-main).
    assert out.exit == 0 and out.data["events_committed"]


def _hook(repo, tmp_path, mode):
    """Run the hook with a stand-in `ddflow` that reports the mode, so the hook's reading
    of `[log].pre_push_events` is what is tested."""
    _project(repo)
    (repo / ".ddflow" / "events" / "loose.jsonl").write_text("{}\n")
    bindir = tmp_path / "bin"
    bindir.mkdir()
    fake = bindir / "ddflow"
    fake.write_text(f"#!/bin/sh\necho \"log.pre_push_events = '{mode}'   [default]\"\n")
    fake.chmod(0o755)
    stub = bindir / "pre-commit"  # present, so the hook runs to its end
    stub.write_text("#!/bin/sh\nexit 0\n")
    stub.chmod(0o755)
    hook = Path(__file__).resolve().parents[1] / "scripts" / "ci" / "pre-push"
    env = {**os.environ, "PATH": f"{bindir}{os.pathsep}{os.environ['PATH']}"}
    return subprocess.run(
        [shutil.which("bash"), str(hook), "origin"], input="", cwd=repo,
        capture_output=True, text=True, check=False, env=env,
    )  # fmt: skip


def test_pre_push_block_mode_refuses(repo, tmp_path):
    p = _hook(repo, tmp_path, "block")
    assert p.returncode == 1 and "refused" in p.stderr, p.stderr


def test_pre_push_off_is_silent(repo, tmp_path):
    p = _hook(repo, tmp_path, "off")
    assert "not committed" not in p.stderr and p.returncode == 0


def test_pre_push_warn_mode_does_not_refuse_for_the_shards(repo, tmp_path):
    p = _hook(repo, tmp_path, "warn")
    assert "not committed" in p.stderr and p.returncode == 0


def test_the_shards_are_read_under_the_log_lock_and_the_commit_is_not(repo, monkeypatch):
    """A ddflow writer cannot append between the whole-line check and the read of the shards;
    the commit, whose hooks can run for minutes, does not hold the lock (the hooks of a
    project must not make every other ddflow command time out)."""
    from ddflow.infra import log as L
    from ddflow.services import eventcommit

    _project(repo)
    held = {}

    def lock_depth(root):
        return L._HELD.get(L._held_key(L.EventLog(root).lock_path), 0)

    real_read = eventcommit._read_whole
    real_git = eventcommit.W.git

    def read(root, rel):
        held["read"] = lock_depth(root)
        return real_read(root, rel)

    def git(root, *args, **kw):
        if args and args[0] == "commit-tree":
            held["commit"] = lock_depth(root)
        return real_git(root, *args, **kw)

    monkeypatch.setattr(eventcommit, "_read_whole", read)
    monkeypatch.setattr(eventcommit.W, "git", git)
    from ddflow.api import knowledge as K

    K.session_end(repo, "s1")
    assert "commit" in held, "the commit never ran, so it proves nothing"
    assert held.get("read", 0) > 0 and held["commit"] == 0, held


def test_a_commit_made_between_the_read_and_the_commit_is_not_reverted(repo, monkeypatch):
    """The private index is built on HEAD as it is when the commit is made: another commit
    that landed after the shards were read keeps its changes in the event-log commit."""
    from ddflow.services import eventcommit

    _project(repo)
    (repo / "other.txt").write_text("v1\n")
    _git(repo, "add", "other.txt")
    _git(repo, "commit", "-qm", "other v1", "--no-verify")
    shard = next((repo / ".ddflow" / "events").glob("*.jsonl"))
    with shard.open("a") as f:
        f.write(shard.read_text().splitlines()[-1] + "\n")
    real = eventcommit._private_index

    def after_someone_commits(root, taken, index):
        (root / "other.txt").write_text("v2\n")
        _git(root, "add", "other.txt")
        _git(root, "commit", "-qm", "other v2", "--no-verify")
        return real(root, taken, index)  # builds on HEAD as it is now

    monkeypatch.setattr(eventcommit, "_private_index", after_someone_commits)
    sha, note = eventcommit.commit_shards(repo, "mine")
    assert sha and "HEAD moved" not in note, (sha, note)
    assert _git(repo, "show", "HEAD:other.txt") == "v2", "the interleaved commit was reverted"
    assert _git(repo, "diff", "--cached", "--name-only") == ""


def test_merge_commits_what_the_after_merge_check_recorded(repo, tmp_path, monkeypatch):
    """The merge-door commit comes after `check_after_merge`, so its ci.result is in it."""
    import json

    bindir = tmp_path / "bin"
    bindir.mkdir()
    pc = bindir / "pre-commit"
    pc.write_text("#!/bin/sh\necho 'ruff check.....................Passed'\n")
    pc.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    _project(repo)
    (repo / ".pre-commit-config.yaml").write_text("repos: []\n")
    (repo / "a.py").write_text("x = 0\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "base")
    code, out, err = run_cli(repo, "--json", "claim", "T1")
    wt = Path(json.loads(out)["worktree"])
    (wt / "a.py").write_text("x = 1\n")
    _git(wt, "commit", "-qam", "work")
    code, out, err = run_cli(repo, "merge", "T1")
    assert code == 0, out + err
    assert _git(repo, "log", "-1", "--format=%s") == "events: merge T1"
    assert "ci.result" in _git(repo, "show", "HEAD")
    assert EC.uncommitted_shards(repo) == []


def test_a_commit_that_lands_just_before_ours_begins_is_kept(repo, monkeypatch):
    """A commit that lands after the index was built is not undone: HEAD no longer is the parent
    the event-log commit was written for, so it is made again on top, and the note says so."""
    from ddflow.services import eventcommit

    _project(repo)
    (repo / "other.txt").write_text("v1\n")
    _git(repo, "add", "other.txt")
    _git(repo, "commit", "-qm", "other v1", "--no-verify")
    shard = next((repo / ".ddflow" / "events").glob("*.jsonl"))
    with shard.open("a") as f:
        f.write(shard.read_text().splitlines()[-1] + "\n")
    real = eventcommit.W.git

    once = []

    def foreign_commit_first(root, *args, **kw):
        if args and args[0] == "commit-tree" and not once:
            once.append(1)
            (root / "other.txt").write_text("v2\n")
            _git(root, "add", "other.txt")
            _git(root, "commit", "-qm", "other v2", "--no-verify")
        return real(root, *args, **kw)

    monkeypatch.setattr(eventcommit.W, "git", foreign_commit_first)
    sha, note = eventcommit.commit_shards(repo, "mine")
    assert sha and "made again" in note, (sha, note)
    assert _git(repo, "show", "HEAD:other.txt") == "v2", "the commit that landed was undone"
    assert _git(repo, "log", "-1", "--format=%s").startswith("events:")
    assert _git(repo, "log", "-2", "--format=%s").splitlines()[1] == "other v2"
    assert eventcommit.uncommitted_shards(repo) == []
    assert _git(repo, "diff", "--cached", "--name-only") == ""


def test_a_commit_that_lands_right_after_ours_is_left_alone(repo, monkeypatch):
    """The remaking is for the commit this door made only: a foreign commit that lands on top
    of it stays, with its file and its subject, and the note says nothing about it."""
    from ddflow.services import eventcommit

    _project(repo)
    shard = next((repo / ".ddflow" / "events").glob("*.jsonl"))
    with shard.open("a") as f:
        f.write(shard.read_text().splitlines()[-1] + "\n")
    real = eventcommit.W.git

    def foreign_commit_after(root, *args, **kw):
        out = real(root, *args, **kw)
        if args and args[0] == "update-ref":
            (root / "extra.txt").write_text("x\n")
            _git(root, "add", "extra.txt")
            _git(root, "commit", "-qm", "foreign work", "--no-verify")
        return out

    monkeypatch.setattr(eventcommit.W, "git", foreign_commit_after)
    sha, note = eventcommit.commit_shards(repo, "mine")
    assert sha and "made again" not in note and "HEAD moved" not in note, (sha, note)
    assert _git(repo, "log", "-1", "--format=%s") == "foreign work"
    assert _git(repo, "show", "HEAD:extra.txt") == "x"


def test_a_merge_with_our_tree_landing_right_after_is_not_taken_for_ours(repo, monkeypatch):
    """A foreign `-s ours` merge has the event-log commit's tree but two parents: it is not
    remade as a single-parent commit (which would drop its second parent), and the sha
    returned is HEAD, the commit that holds the shards."""
    from ddflow.services import eventcommit

    _project(repo)
    _git(repo, "branch", "side")
    shard = next((repo / ".ddflow" / "events").glob("*.jsonl"))
    with shard.open("a") as f:
        f.write(shard.read_text().splitlines()[-1] + "\n")
    _git(repo, "checkout", "-q", "side")
    (repo / "side.txt").write_text("s\n")
    _git(repo, "add", "side.txt")
    _git(repo, "commit", "-qm", "side work", "--no-verify")
    _git(repo, "checkout", "-q", "main")
    real = eventcommit.W.git

    def merge_after(root, *args, **kw):
        out = real(root, *args, **kw)
        if args and args[0] == "update-ref":
            # what `merge -s ours side` makes: HEAD's own tree under two parents
            merged = _git(
                root,
                "commit-tree",
                "HEAD^{tree}",
                "-p",
                "HEAD",
                "-p",
                "side",
                "-m",
                "foreign merge",
            )
            _git(root, "update-ref", "HEAD", merged)
        return out

    monkeypatch.setattr(eventcommit.W, "git", merge_after)
    sha, note = eventcommit.commit_shards(repo, "mine")
    assert "made again" not in note, note
    assert _git(repo, "log", "-1", "--format=%s") == "foreign merge"
    assert len(_git(repo, "log", "-1", "--format=%P").split()) == 2  # its parents are intact
    assert sha == _git(repo, "rev-parse", "HEAD")


def test_a_message_git_folds_is_still_recognised_as_ours(repo, monkeypatch):
    from ddflow.services import eventcommit

    _project(repo)
    (repo / "other.txt").write_text("v1\n")
    _git(repo, "add", "other.txt")
    _git(repo, "commit", "-qm", "other v1", "--no-verify")
    shard = next((repo / ".ddflow" / "events").glob("*.jsonl"))
    with shard.open("a") as f:
        f.write(shard.read_text().splitlines()[-1] + "\n")
    real = eventcommit.W.git

    once = []

    def foreign_commit_first(root, *args, **kw):
        if args and args[0] == "commit-tree" and not once:
            once.append(1)
            (root / "other.txt").write_text("v2\n")
            _git(root, "add", "other.txt")
            _git(root, "commit", "-qm", "other v2", "--no-verify")
        return real(root, *args, **kw)

    monkeypatch.setattr(eventcommit.W, "git", foreign_commit_first)
    _, note = eventcommit.commit_shards(repo, "mine  \n", "events: {reason}   \n\n")
    assert "made again" in note, note
    assert _git(repo, "show", "HEAD:other.txt") == "v2"


def test_a_commit_msg_hook_that_rewrites_the_subject_is_skipped_now(repo, monkeypatch):
    """`--no-verify` skips the commit-msg hook (bug B-events-commit-races-shared-main): no
    subject rewrite, and a foreign commit that lands before ours is still kept (the
    commit is made again on top of it)."""
    from ddflow.services import eventcommit

    _project(repo)
    (repo / "other.txt").write_text("v1\n")
    _git(repo, "add", "other.txt")
    _git(repo, "commit", "-qm", "other v1", "--no-verify")
    hook = repo / ".git" / "hooks" / "commit-msg"
    hook.write_text("#!/bin/sh\nsed -i '1s/^/JIRA-1: /' \"$1\"\n")
    hook.chmod(0o755)
    shard = next((repo / ".ddflow" / "events").glob("*.jsonl"))
    with shard.open("a") as f:
        f.write(shard.read_text().splitlines()[-1] + "\n")
    real = eventcommit.W.git

    once = []

    def foreign_commit_first(root, *args, **kw):
        if args and args[0] == "commit-tree" and not once:
            once.append(1)
            (root / "other.txt").write_text("v2\n")
            _git(root, "add", "other.txt")
            _git(root, "commit", "-qm", "other v2", "--no-verify")
        return real(root, *args, **kw)

    monkeypatch.setattr(eventcommit.W, "git", foreign_commit_first)
    sha, note = eventcommit.commit_shards(repo, "mine")
    assert sha and "made again" in note, (sha, note)
    assert _git(repo, "show", "HEAD:other.txt") == "v2", "the commit that landed was undone"
    assert _git(repo, "log", "-1", "--format=%s") == "events: mine", "the hook was not skipped"


def test_no_hook_and_no_failing_git_log_can_mislead_the_event_commit(repo, monkeypatch):
    """The commit is known by the id git wrote it under, so nothing a hook prints or stages and
    nothing `git log` cannot answer decides which commit is ours: no hook runs, no log is read."""
    from ddflow.services import eventcommit

    _project(repo)
    for name in ("post-commit", "prepare-commit-msg", "commit-msg", "pre-commit"):
        hook = repo / ".git" / "hooks" / name
        hook.write_text(f'#!/bin/sh\necho "[abc1234] previous"\ntouch "{repo}/{name}.ran"\n')
        hook.chmod(0o755)
    shard = next((repo / ".ddflow" / "events").glob("*.jsonl"))
    with shard.open("a") as f:
        f.write(shard.read_text().splitlines()[-1] + "\n")
    before = _git(repo, "rev-parse", "HEAD")
    real = eventcommit.W.git

    def cannot_log(root, *args, **kw):
        if args and args[0] == "log":
            return eventcommit.G.GitResult(1, "", "boom")
        return real(root, *args, **kw)

    monkeypatch.setattr(eventcommit.W, "git", cannot_log)
    sha, note = eventcommit.commit_shards(repo, "mine")
    assert sha == _git(repo, "rev-parse", "HEAD") and note == "", (sha, note)
    assert _git(repo, "rev-parse", "HEAD^") == before
    assert not list(repo.glob("*.ran"))


def _dirty_shard(repo):
    shard = next((repo / ".ddflow" / "events").glob("*.jsonl"))
    with shard.open("a") as f:
        f.write(shard.read_text().splitlines()[-1] + "\n")


@pytest.mark.parametrize("step", ["read-tree", "update-ref", "remake"])
def test_a_commit_of_the_same_shard_that_lands_first_is_not_overwritten(repo, monkeypatch, step):
    """The bytes to commit were read before it: laid over it, they would take its lines out."""
    from ddflow.services import eventcommit

    _project(repo)
    _dirty_shard(repo)
    shard = next((repo / ".ddflow" / "events").glob("*.jsonl"))
    rel = str(shard.relative_to(repo))
    real, once, moved = eventcommit.W.git, [], []

    def same_shard():
        once.append(1)
        with shard.open("a") as f:
            f.write('{"peer": 1}\n')
        _git(repo, "add", "--", rel)
        _git(repo, "commit", "-qm", "peer's events", "--no-verify", "--", rel)

    def git(root, *args, **kw):
        if step == "remake":  # first an unrelated commit wins, then the shard's, before the remake
            if args[:1] == ("update-ref",) and not moved:
                moved.append(1)
                _git(repo, "commit", "-qm", "unrelated", "--no-verify", "--allow-empty")
            elif args[:1] == ("rev-parse",) and moved and not once:
                same_shard()
        elif args[:1] == (step,) and not once:
            same_shard()
        return real(root, *args, **kw)

    if step == "read-tree":  # HEAD is asked for just before it
        real_index = eventcommit._private_index

        def index(*a, **kw):
            if not once:
                same_shard()
            return real_index(*a, **kw)

        monkeypatch.setattr(eventcommit, "_private_index", index)
    monkeypatch.setattr(eventcommit.W, "git", git)
    sha, note = eventcommit.commit_shards(repo, "mine")
    assert once and sha == "" and "changed the same shards" in note, (sha, note)
    assert _git(repo, "log", "-1", "--format=%s") == "peer's events"
    assert '{"peer": 1}' in _git(repo, "show", f"HEAD:{rel}") and '{"peer": 1}' in shard.read_text()


def test_an_event_commit_is_not_made_when_git_cannot_say_what_head_is(repo, monkeypatch):
    from ddflow.services import eventcommit

    _project(repo)
    _dirty_shard(repo)
    head = _git(repo, "rev-parse", "HEAD")
    real = eventcommit.W.git

    def no_head(root, *args, **kw):
        if args == ("rev-parse", "-q", "--verify", "HEAD"):
            return eventcommit.G.GitResult(-1, "", "timed out", unavailable=True, timed_out=True)
        return real(root, *args, **kw)

    monkeypatch.setattr(eventcommit.W, "git", no_head)
    sha, note = eventcommit.commit_shards(repo, "mine")
    assert sha == "" and "could not say what HEAD is" in note
    assert _git(repo, "rev-parse", "HEAD") == head


def test_an_event_commit_is_not_made_unsigned_when_git_cannot_say(repo, monkeypatch):
    from ddflow.services import eventcommit

    _project(repo)
    _dirty_shard(repo)
    head = _git(repo, "rev-parse", "HEAD")
    real = eventcommit.W.git

    def cannot_ask(root, *args, **kw):
        if "commit.gpgsign" in args:
            return eventcommit.G.GitResult(128, "", "fatal: bad config line 3")
        return real(root, *args, **kw)

    monkeypatch.setattr(eventcommit.W, "git", cannot_ask)
    sha, note = eventcommit.commit_shards(repo, "mine")
    assert sha == "" and "whether commits are signed" in note
    assert _git(repo, "rev-parse", "HEAD") == head


def test_every_event_commit_is_signed_where_the_project_signs(repo, monkeypatch):
    from ddflow.services import eventcommit

    _project(repo)
    shard = next((repo / ".ddflow" / "events").glob("*.jsonl"))
    digest = "ab" * 32
    blob = repo / ".ddflow" / "blobs" / digest[:2] / f"{digest}.json"
    blob.parent.mkdir(parents=True)
    blob.write_text("{}")
    with shard.open("a") as f:  # evidence out of line: it lands in a commit of its own, first
        f.write(f'{{"kind": "x", "e": {{"$blob": "sha256:{digest}"}}}}\n')
    _git(repo, "config", "commit.gpgsign", "true")
    real, made = eventcommit.W.git, []

    def git(root, *args, **kw):
        if args[:1] == ("commit-tree",):
            made.append(args)
            args = tuple(a for a in args if a != "-S")  # no key here: only that it was asked
        return real(root, *args, **kw)

    monkeypatch.setattr(eventcommit.W, "git", git)
    assert eventcommit.commit_shards(repo, "mine", only=frozenset({shard.name}))[0]
    assert len(made) == 2 and all("-S" in args for args in made)


def _other_lane_shard(repo, name="lane-other-abc123.jsonl"):
    p = repo / ".ddflow" / "events" / name
    p.write_text('{"a": 1}\n')
    return f".ddflow/events/{name}"


def test_a_door_commits_only_its_own_lanes_shard(repo):
    """B-events-commit-sweeps-other-lanes-shards: another lane's dirty shard is left to its
    own commit (not lost: still on disk, still listed uncommitted)."""
    from ddflow.api import knowledge as K

    _project(repo)
    other = _other_lane_shard(repo)
    out = K.session_end(repo, "s1")
    assert "events_committed" in out.data
    files = _git(repo, "show", "--name-only", "--format=", "HEAD").splitlines()
    assert files and other not in files
    assert EC.uncommitted_shards(repo) == [other]
    assert (repo / other).read_text() == '{"a": 1}\n'


def test_scope_all_still_commits_every_shard(repo):
    from ddflow.api import knowledge as K

    _project(repo)
    assert run_cli(repo, "config", "log.commit_events_scope", "all")[0] == 0
    _git(repo, "commit", "-qam", "config")
    other = _other_lane_shard(repo)
    K.session_end(repo, "s1")
    files = _git(repo, "show", "--name-only", "--format=", "HEAD").splitlines()
    assert other in files


def test_an_unknown_scope_is_rejected_before_any_door(repo):
    """An invalid scope cannot silently widen an own-lane commit into an all-lane one.

    B-events-commit-sweeps-other-lanes-shards: the config boundary refuses the bad value,
    so no door runs and no shard can be swept into a commit by that fallback.
    """
    import pytest

    from ddflow.config import Config

    _project(repo)
    other = _other_lane_shard(repo)
    (repo / ".ddflow" / "config.toml").write_text(
        '[log]\ncommit_events_scope = "own "\n', encoding="utf-8"
    )
    before = _git(repo, "rev-parse", "HEAD")
    with pytest.raises(ValueError, match=r"log\.commit_events_scope.*not a scope"):
        Config.load(repo)
    assert _git(repo, "rev-parse", "HEAD") == before
    assert other in EC.uncommitted_shards(repo)


def _lane_shard_with_blob(repo, name, value):
    import json

    from ddflow.core import blobref as B
    from ddflow.infra.blobstore import BlobStore

    raw = B.body(value)
    ref = B.address(raw)
    store = BlobStore(repo)
    store.put(ref, raw)
    rel = _other_lane_shard(repo, name)
    (repo / rel).write_text(
        json.dumps({"kind": "x", "evidence": {"tail": {B.KEY: ref}}}) + "\n", encoding="utf-8"
    )
    return rel, str(store.path(ref).relative_to(repo))


def test_own_scope_commits_blobs_separately_from_the_naming_shard(repo):
    """B-events-commit-sweeps-other-lanes-shards: reverting a shard cannot remove its evidence."""
    _project(repo)
    mine, mine_blob = _lane_shard_with_blob(repo, "lane-mine-def456.jsonl", "mine")
    other, other_blob = _lane_shard_with_blob(repo, "lane-other-abc123.jsonl", "other")
    sha, note = EC.commit_shards(repo, "mine", only=frozenset({Path(mine).name}))
    assert sha, note
    files = _git(repo, "show", "--name-only", "--format=", "HEAD").splitlines()
    assert files == [mine]
    neutral = _git(repo, "show", "--name-only", "--format=", "HEAD^").splitlines()
    assert neutral == [mine_blob]
    assert other not in files and other not in neutral
    assert other_blob not in files and other_blob not in neutral
    assert EC.uncommitted_blobs(repo) == [other_blob]


def test_reverting_one_lane_does_not_remove_a_shared_blob(repo):
    """B-events-commit-sweeps-other-lanes-shards: jointly named evidence has no single owner."""
    _project(repo)
    mine, shared_blob = _lane_shard_with_blob(repo, "lane-mine-def456.jsonl", "shared")
    other, other_blob = _lane_shard_with_blob(repo, "lane-other-abc123.jsonl", "shared")
    assert shared_blob == other_blob

    first, note = EC.commit_shards(repo, "mine", only=frozenset({Path(mine).name}))
    assert first, note
    second, second_note = EC.commit_shards(repo, "other", only=frozenset({Path(other).name}))
    assert second, second_note
    assert _git(repo, "ls-files", "--", shared_blob) == shared_blob

    _git(repo, "revert", "--no-edit", first)
    assert (repo / shared_blob).is_file()
    assert _git(repo, "ls-files", "--", shared_blob) == shared_blob
    assert shared_blob not in EC.uncommitted_blobs(repo)


def test_a_crashed_lanes_shard_is_listed_by_doctor_and_recoverable(repo):
    """B-events-commit-sweeps-other-lanes-shards: a lane that died without a door leaves its
    shard uncommitted under the own scope; `doctor` names its owner and the exact recovery
    command, and that command commits it (nothing is lost)."""
    from ddflow.api import knowledge as K
    from ddflow.api.reporting import health

    _project(repo)
    other = _other_lane_shard(repo)
    K.session_end(repo, "s1")
    notes = health._loose_shards(repo)
    assert len(notes) == 1 and "lane-other-abc123" in notes[0]
    assert "git add .ddflow/events" in notes[0]
    _git(repo, "add", ".ddflow/events")
    _git(repo, "commit", "-qm", "events", "--", ".ddflow/events")
    assert EC.uncommitted_shards(repo) == []
    assert other in _git(repo, "show", "--name-only", "--format=", "HEAD").splitlines()
