"""Bf128a2319a: with no lease snapshot the per-edit guard allowed every write unchecked: in a
repository that never had a lease, and in every fresh clone or container until its first lease
call. The guard now builds the snapshot from the event log when it is MISSING or unreadable, so an edit needs a
claim from the very first one (operator, Q39f9e551ec). ``locks.snapshot = off`` stays allowed."""

from __future__ import annotations

import contextlib

import pytest
from _cli_helpers import run_cli
from _templates import installed_project, new_git_repo

from ddflow.core import leasesnap as H
from ddflow.infra.log import EventLog
from ddflow.services.leases import snapshot as SNAP
from ddflow.services.swarm import lanehooks_check as CK


@pytest.fixture
def repo(tmp_path):
    return installed_project(tmp_path / "repo")


def _write(repo, path, agent="bot"):
    return CK.verdict(repo, agent, [path], repo, root=repo)


def _drop_snapshot(repo):
    H.path_of(repo).unlink(missing_ok=True)


def test_a_repository_that_never_had_a_lease_refuses_the_first_write(repo):
    _drop_snapshot(repo)
    code, why = _write(repo, "a.txt")
    assert code == CK.REFUSE and "holds no live lease" in why, why
    assert H.read(repo).status == H.OK  # built once, then read


def test_a_fresh_clone_reads_the_leases_the_log_records(repo):
    assert run_cli(repo, "task", "add", "T1", "--title", "t", "--globs", "a.txt")[0] == 0
    assert run_cli(repo, "claim", "T1", "--no-worktree", agent="bot")[0] == 0
    _drop_snapshot(repo)  # the snapshot is machine-local: a clone has the log without it
    assert _write(repo, "a.txt") == (0, "")
    _drop_snapshot(repo)
    code, why = _write(repo, "b.txt")
    assert code == CK.REFUSE and "outside the item's lease globs" in why, why


def test_the_snapshot_switched_off_still_allows_and_says_so(repo):
    local = repo / ".ddflow" / "local" / "config.toml"
    local.parent.mkdir(parents=True, exist_ok=True)
    local.write_text("[locks]\nsnapshot = false\n")
    _drop_snapshot(repo)
    code, why = _write(repo, "a.txt")
    assert code == 0 and "not checked" in why, why
    assert not H.path_of(repo).exists()


def test_a_directory_with_no_ddflow_log_is_left_alone(tmp_path):
    code, why = _write(tmp_path, "a.txt")
    assert code == 0 and "not checked" in why, why
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("torn", ["{torn", "not json", '{"schema": 1, "data": {}}'])
def test_a_torn_or_unreadable_snapshot_is_rebuilt_too(repo, torn):
    """It says nothing about who holds what, the same as none (operator, Q373058f934)."""
    H.path_of(repo).parent.mkdir(parents=True, exist_ok=True)
    H.path_of(repo).write_text(torn)
    code, why = _write(repo, "a.txt")
    assert code == CK.REFUSE and "holds no live lease" in why, why
    assert H.read(repo).status == H.OK


def test_a_snapshot_a_newer_ddflow_wrote_is_left_alone(repo):
    newer = '{"schema": 99, "data": {"leases": {}}}'
    H.path_of(repo).parent.mkdir(parents=True, exist_ok=True)
    H.path_of(repo).write_text(newer)
    code, why = _write(repo, "a.txt")
    assert code == 0 and "not checked" in why, why
    assert H.path_of(repo).read_text() == newer


def test_a_project_whose_log_is_still_empty_refuses_too(tmp_path):
    root = new_git_repo(tmp_path / "empty")  # a tracked file, `.ddflow` and no event yet
    (root / ".ddflow").mkdir()
    code, why = _write(root, "README.md")
    assert code == CK.REFUSE and "holds no live lease" in why, why


def test_a_busy_log_lock_refuses_and_says_to_try_again(repo, monkeypatch):
    """Another hook is folding: waiting out its lock must not turn into an unchecked write."""

    def busy(self):
        raise TimeoutError("the events lock is held")

    _drop_snapshot(repo)
    monkeypatch.setattr(EventLog, "transaction", busy)
    code, why = _write(repo, "a.txt")
    assert code == CK.REFUSE and "try the call again" in why and "in time" in why, why


def test_an_outside_only_write_builds_nothing(repo, monkeypatch):
    """It is not judged, so nothing waits for the lock or folds the log for it. The calls are
    recorded: an exception raised in their place would be swallowed by the fail-open paths."""
    built = []
    monkeypatch.setattr(CK, "build_if_missing", lambda root: built.append(root) or "")
    _drop_snapshot(repo)
    outside = str(repo.parent / "elsewhere.txt")
    assert CK.verdict(repo, "bot", [outside], repo, root=repo, project_only=True)[0] == 0
    assert built == []
    CK.verdict(repo, "bot", [outside, "a.txt"], repo, root=repo, project_only=True)
    assert built == [repo]  # one path inside is enough


def test_a_store_that_times_out_refuses_too_and_says_to_try_again(repo, monkeypatch):
    """A transient timeout must not end in the unchecked write, lock or store."""

    def slow(*_args, **_kwargs):
        raise TimeoutError("the store timed out")

    _drop_snapshot(repo)
    monkeypatch.setattr(SNAP.LocalStore, "update", slow)  # the store's own lock, under `apply`
    code, why = _write(repo, "a.txt")
    assert code == CK.REFUSE and "could not be built in time" in why, why


def test_a_timeout_before_anything_is_built_is_not_a_refusal(repo, monkeypatch):
    """Reading the settings is not building: with the snapshot switched off, nothing may refuse."""

    def slow(*_args, **_kwargs):
        raise TimeoutError("the config read timed out")

    _drop_snapshot(repo)
    monkeypatch.setattr(SNAP.Config, "load", slow)
    assert SNAP.build_if_missing(repo) == ""


def test_the_log_is_read_without_the_log_lock_and_later_events_still_count(repo, monkeypatch):
    """A fold takes seconds on a large log: claims and heartbeats must not queue behind it. What
    is appended while it reads is applied under the lock before the file is written."""
    assert run_cli(repo, "task", "add", "T1", "--title", "t", "--globs", "a.txt")[0] == 0
    _drop_snapshot(repo)
    locked, seen, sized, written = [], [], [], []
    real_fold, real_lock = SNAP.from_log, EventLog.transaction
    real_sizes, real_apply = SNAP._sizes, SNAP.apply

    def sizes(log):
        sized.append(bool(locked))
        return real_sizes(log)

    def apply(*args, **kwargs):
        written.append(bool(locked))
        return real_apply(*args, **kwargs)

    @contextlib.contextmanager
    def lock(self):
        with real_lock(self) as log:
            locked.append(True)
            try:
                yield log
            finally:
                locked.pop()

    def fold(*args, **kwargs):
        got = real_fold(*args, **kwargs)
        seen.append(bool(locked))
        if len(seen) == 1:  # a claim lands while the fold has read the log
            assert run_cli(repo, "claim", "T1", "--no-worktree", agent="bot")[0] == 0
            _drop_snapshot(repo)  # its own append hook wrote one; the guard's build goes on
        return got

    monkeypatch.setattr(EventLog, "transaction", lock)
    monkeypatch.setattr(SNAP, "from_log", fold)
    monkeypatch.setattr(SNAP, "_sizes", sizes)
    monkeypatch.setattr(SNAP, "apply", apply)
    assert _write(repo, "a.txt") == (0, "")
    assert seen == [False], seen  # one fold, outside the lock
    assert sized[0] is True, sized  # positions taken under it: never inside a half-written line
    assert written[-1] is True, written  # the catch-up and the write are under it
    assert H.read(repo).leases["T1"]["holder"] == "bot"  # the claim that came meanwhile


def test_a_config_changed_while_the_log_is_read_folds_again(repo, monkeypatch):
    """The file is stamped with the settings in force; a fold made under other ones (another
    grace) is not written under that stamp."""
    _drop_snapshot(repo)
    folds = []
    real = SNAP.from_log

    def fold(*args, **kwargs):
        got = real(*args, **kwargs)
        folds.append(1)
        if len(folds) == 1:
            local = repo / ".ddflow" / "local" / "config.toml"
            local.parent.mkdir(parents=True, exist_ok=True)
            local.write_text("[lease]\ngrace_s = 4321\n")
        return got

    monkeypatch.setattr(SNAP, "from_log", fold)
    assert _write(repo, "a.txt")[0] == CK.REFUSE
    assert len(folds) == 2
    assert H.read(repo).grace_s == 4321
