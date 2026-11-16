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
from ddflow.core import leasesnap as hooksnap
from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.services import leases as L
from ddflow.services.swarm import lanehooks_check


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
    # A directory glob holding every hot file warns with the file name (not just anything)
    # and the file-level alternative the amended acceptance promises.
    every = hot_file_warnings(cfg, ["ddflow/**"])
    assert any("ddflow/core/model.py" in w and "file-level" in w for w in every)
    # A concrete file glob is not a directory: no warning.
    assert hot_file_warnings(cfg, ["ddflow/core/model.py"]) == []
    # No configured hot file: no warning.
    empty = SimpleNamespace(locks=SimpleNamespace(hot_files=[]))
    assert hot_file_warnings(empty, ["ddflow/**"]) == []


def test_acquire_files_refuses_a_declared_lease(repo):
    # rubber_duck #3: exact files are acquired only on a LAZY lease; a declared lease's
    # globs are its exclusive lease, so a first-write acquire on it is refused, not silently
    # recorded as held files other lazy acquirers would then ignore.
    run_cli(repo, "init")
    run_cli(repo, "task", "add", "T1", "--title", "t", "--globs", "dir/**")
    assert run_cli(repo, "claim", "T1", agent="a")[0] == 0
    with pytest.raises(L.LeaseError):
        L.acquire_files(EventLog(repo), Config.load(repo), "T1", "a", ["dir/x.py"])


def test_renewal_coerces_an_unknown_mode_to_declared(repo):
    # rubber_duck #1: `_attach_fields` folds a renewal's `mode` into the closed set; an
    # unknown value (`lazyish`) is never stored on the lease as if it were a mode.
    run_cli(repo, "init")
    assert run_cli(repo, "config", "locks.acquire", "lazy")[0] == 0
    run_cli(repo, "task", "add", "T1", "--title", "t", "--globs", "dir/**")
    assert run_cli(repo, "claim", "T1", agent="a")[0] == 0
    assert _lease_of(repo, "T1").mode == "lazy"
    EventLog(repo).append("lease.renewed", "T1", {"holder": "a", "mode": "lazyish"})
    assert _lease_of(repo, "T1").mode == "declared"


def test_snapshot_held_entries_are_exact_files():
    # rubber_duck #2 / critic: `held` is exact files; a glob character there is a legal
    # POSIX file name and is RECORDED literally (it is matched by exact path elsewhere,
    # never read as "every file under it"), and a non-list is malformed.
    assert hooksnap._lease(
        {
            "holder": "a",
            "globs": [],
            "renewed_at": 0,
            "ttl_s": 1,
            "mode": "lazy",
            "held": ["a[1].py"],
        }
    )["held"] == ["a[1].py"]
    with pytest.raises(ValueError):
        hooksnap._lease(
            {
                "holder": "a",
                "globs": [],
                "renewed_at": 0,
                "ttl_s": 1,
                "mode": "lazy",
                "held": "notalist",
            }
        )


def test_lazy_acquire_conflict_is_a_refusal_not_a_crash(repo):
    # rubber_duck #5: a competing first write to a file another live LAZY lease already holds
    # is a REFUSAL naming the holder, not a fail-open "could not run" that lets the write in.
    run_cli(repo, "init")
    assert run_cli(repo, "config", "locks.acquire", "lazy")[0] == 0
    run_cli(repo, "task", "add", "T1", "--title", "t", "--globs", "dir/**")
    run_cli(repo, "task", "add", "T2", "--title", "t", "--globs", "dir/x.py")
    assert run_cli(repo, "claim", "T1", agent="a")[0] == 0
    assert run_cli(repo, "claim", "T2", agent="b")[0] == 0
    cfg = Config.load(repo)
    assert L.acquire_files(EventLog(repo), cfg, "T1", "a", ["dir/x.py"]) == ["dir/x.py"]
    code, msg = lanehooks_check._acquire(repo, "b", "T2", [], ["dir/x.py"])
    assert code == lanehooks_check.REFUSE
    assert "a" in msg
