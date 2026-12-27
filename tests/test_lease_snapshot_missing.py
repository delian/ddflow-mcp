"""Bf128a2319a: with no lease snapshot the per-edit guard allowed every write unchecked: in a
repository that never had a lease, and in every fresh clone or container until its first lease
call. The guard now builds the snapshot from the event log when it is MISSING, so an edit needs a
claim from the very first one (operator, Q39f9e551ec). ``locks.snapshot = off`` stays allowed."""

from __future__ import annotations

import subprocess

import pytest
from _cli_helpers import run_cli

from ddflow.core import leasesnap as H
from ddflow.services.swarm import lanehooks_check as CK


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    for argv in (
        ["init", "-q", "-b", "main"],
        ["config", "user.email", "t@example.invalid"],
        ["config", "user.name", "t"],
    ):
        subprocess.run(["git", "-C", str(root), *argv], check=True)
    (root / "a.txt").write_text("a\n")
    subprocess.run(["git", "-C", str(root), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(root), "commit", "-qm", "init"], check=True)
    assert run_cli(root, "init")[0] == 0
    return root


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


def test_a_torn_snapshot_is_not_rebuilt_by_the_guard(repo):
    """Only a MISSING one (the answer's words): a torn or stale file keeps the old notice."""
    H.path_of(repo).parent.mkdir(parents=True, exist_ok=True)
    H.path_of(repo).write_text("{torn")
    code, why = _write(repo, "a.txt")
    assert code == 0 and "not checked" in why, why
