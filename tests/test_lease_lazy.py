"""Lazy lease acquisition (DX-lease-lazy-acquire).

`[locks].acquire` chooses how a claim takes its leases: `declared` (today) acquires the whole
declared globs as exclusive leases at claim and refuses on prefix overlap; `lazy` records the
globs as advisory intent only, grants a claim whose globs overlap another's by prefix, and
delegates the exact-file lease to the pre-edit hook at first write. A whole-directory glob
over a configured hot file warns at claim and proposes the file-level alternative.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from conftest import run_cli

from ddflow.api._globwarn import hot_file_warnings
from ddflow.config import Config
from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.services import leases as L


def _lease_of(repo, item):
    st = fold(EventLog(repo).read_all(), strict=False)
    return st.items[item].lease


def test_locks_acquire_defaults_declared(repo):
    assert Config.load(repo).locks.acquire == "declared"


def test_declared_claim_still_refuses_prefix_overlap(repo):
    run_cli(repo, "init")
    run_cli(repo, "task", "add", "T1", "--title", "t", "--globs", "dir/**")
    run_cli(repo, "task", "add", "T2", "--title", "t", "--globs", "dir/x.py")
    assert run_cli(repo, "claim", "T1", agent="a")[0] == 0
    code, _o, _e = run_cli(repo, "claim", "T2", agent="b")
    assert code == 3  # prefix overlap: dir/** covers dir/x.py


def test_lazy_claim_grants_prefix_overlap_and_records_mode(repo):
    run_cli(repo, "init")
    assert run_cli(repo, "config", "locks.acquire", "lazy")[0] == 0
    run_cli(repo, "task", "add", "T1", "--title", "t", "--globs", "dir/**")
    run_cli(repo, "task", "add", "T2", "--title", "t", "--globs", "dir/x.py")
    assert run_cli(repo, "claim", "T1", agent="a")[0] == 0
    code, _o, _e = run_cli(repo, "claim", "T2", agent="b")
    assert code == 0  # advisory globs: no refusal on prefix overlap
    lease = _lease_of(repo, "T2")
    assert lease.mode == "lazy"
    assert lease.held == []


def test_acquire_files_extends_held_idempotently(repo):
    run_cli(repo, "init")
    assert run_cli(repo, "config", "locks.acquire", "lazy")[0] == 0
    run_cli(repo, "task", "add", "T1", "--title", "t", "--globs", "dir/**")
    assert run_cli(repo, "claim", "T1", agent="a")[0] == 0
    log = EventLog(repo)
    cfg = Config.load(repo)
    assert L.acquire_files(log, cfg, "T1", "a", ["dir/x.py"]) == ["dir/x.py"]
    held = fold(log.read_all(), strict=False).items["T1"].lease.held
    assert held == ["dir/x.py"]
    # Idempotent: acquiring an already-held file changes nothing, ever.
    assert L.acquire_files(log, cfg, "T1", "a", ["dir/x.py"]) == ["dir/x.py"]
    assert fold(log.read_all(), strict=False).items["T1"].lease.held == ["dir/x.py"]


def test_acquire_files_refuses_when_not_the_holder(repo):
    run_cli(repo, "init")
    assert run_cli(repo, "config", "locks.acquire", "lazy")[0] == 0
    run_cli(repo, "task", "add", "T1", "--title", "t", "--globs", "dir/**")
    assert run_cli(repo, "claim", "T1", agent="a")[0] == 0
    log = EventLog(repo)
    with pytest.raises(L.LeaseError):
        L.acquire_files(log, Config.load(repo), "T1", "someone-else", ["dir/x.py"])


def test_acquire_files_refuses_a_file_another_live_lease_holds(repo):
    run_cli(repo, "init")
    assert run_cli(repo, "config", "locks.acquire", "lazy")[0] == 0
    run_cli(repo, "task", "add", "T1", "--title", "t", "--globs", "dir/**")
    run_cli(repo, "task", "add", "T2", "--title", "t", "--globs", "dir/x.py")
    assert run_cli(repo, "claim", "T1", agent="a")[0] == 0
    assert run_cli(repo, "claim", "T2", agent="b")[0] == 0
    log = EventLog(repo)
    cfg = Config.load(repo)
    assert L.acquire_files(log, cfg, "T1", "a", ["dir/x.py"]) == ["dir/x.py"]
    # dir/x.py is now a's held file: b's first write to it is refused, naming a.
    with pytest.raises(L.LeaseError):
        L.acquire_files(log, cfg, "T2", "b", ["dir/x.py"])


def test_hot_file_warning_names_directory_holding_hot_files():
    cfg = SimpleNamespace(locks=SimpleNamespace(hot_files=["ddflow/core/model.py"]))
    # A directory glob holding every hot file warns with the list.
    assert hot_file_warnings(cfg, ["ddflow/**"])
    # A concrete file glob is not a directory: no warning.
    assert hot_file_warnings(cfg, ["ddflow/core/model.py"]) == []
    # No configured hot file: no warning.
    empty = SimpleNamespace(locks=SimpleNamespace(hot_files=[]))
    assert hot_file_warnings(empty, ["ddflow/**"]) == []
