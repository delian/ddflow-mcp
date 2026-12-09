"""B-claim-timeout-after-lease: event append contention after lease acquisition must not
make claim return could-not-run while holding the lease and worktree."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from conftest import run_cli

from ddflow.api.lifecycle import claim
from ddflow.core import outcome as O
from ddflow.infra.log import EventLog
from ddflow.infra.log._lock import AppendLockTimeout


@pytest.fixture
def project(repo: Path) -> Path:
    assert run_cli(repo, "init")[0] == 0
    assert run_cli(repo, "task", "add", "T1", "--title", "one", "--globs", "a.txt")[0] == 0
    return repo


def test_claim_returns_consistent_lease_when_post_bind_append_times_out(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_append = EventLog.append

    def flaky_append(self, kind: str, subject: str, data=None, **kwargs):
        if kind == "item.started":
            raise AppendLockTimeout("contended events.lock (waited 30s)")
        return real_append(self, kind, subject, data, **kwargs)

    monkeypatch.setattr(EventLog, "append", flaky_append)

    out = claim(project, "T1", agent="me")
    assert out.ok, f"expected claim to succeed, got exit={out.exit} reason={out.reason}"
    assert out.data["item"] == "T1"
    assert out.data["holder"] == "me"
    assert out.data["worktree"]
    assert Path(out.data["worktree"]).is_dir()
    assert out.data["branch"] == "ddflow/T1"


def test_claim_handles_timeout_during_worktree_bind_without_silent_could_not_run(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_append = EventLog.append

    def always_timeout_after_lease(self, kind: str, subject: str, data=None, **kwargs):
        if kind in ("worktree.created", "lease.released"):
            raise AppendLockTimeout("contended events.lock (waited 30s)")
        return real_append(self, kind, subject, data, **kwargs)

    monkeypatch.setattr(EventLog, "append", always_timeout_after_lease)

    out = claim(project, "T1", agent="me")
    assert out.exit != O.NOTHING, "must not return could-not-run while holding the lease"
    assert not out.ok
    assert "lease" in (out.reason or "").lower()
    assert "T1" in (out.reason or "")


def test_claim_releases_lease_when_worktree_bind_times_out_and_undo_succeeds(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_append = EventLog.append

    def timeout_bind_only(self, kind: str, subject: str, data=None, **kwargs):
        if kind == "worktree.created":
            raise AppendLockTimeout("contended events.lock (waited 30s)")
        return real_append(self, kind, subject, data, **kwargs)

    monkeypatch.setattr(EventLog, "append", timeout_bind_only)

    with pytest.raises(AppendLockTimeout):
        claim(project, "T1", agent="me")

    rc, out, _ = run_cli(project, "--json", "show", "T1")
    assert rc == 0
    data = json.loads(out)
    assert not (data.get("item", data).get("lease"))


def test_claim_does_not_return_ok_or_could_not_run_when_reopen_stale_merge_times_out(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ddflow.infra.log import EventLog as _EventLog

    log = _EventLog(project, agent_id="me")
    log.append("worktree.merged", "T1", {"sha": "deadbeef1234", "base": "main"})

    real_append = EventLog.append

    def timeout_reworked(self, kind: str, subject: str, data=None, **kwargs):
        if kind in ("item.reworked", "lease.released"):
            raise AppendLockTimeout("contended events.lock (waited 30s)")
        return real_append(self, kind, subject, data, **kwargs)

    monkeypatch.setattr(EventLog, "append", timeout_reworked)

    out = claim(project, "T1", agent="me")
    assert not out.ok, "must not return ok with merged_sha still set in the log"
    assert out.exit != O.NOTHING, "must not return could-not-run while holding the lease"
    assert "item.reworked" in (out.reason or "")
    assert "lease" in (out.reason or "").lower()


def test_reclaim_submodule_refusal_keeps_submodule_reason_when_held_before(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert claim(project, "T1", agent="me").ok
    monkeypatch.setattr(
        __import__("ddflow.api.lifecycle.claim", fromlist=["_tree_check"]),
        "_tree_check",
        lambda *_a, **_k: O.refused("item.claimed", "submodule not initialised", id="T1"),
    )
    out = claim(project, "T1", agent="me")
    assert out.exit == O.REFUSED
    assert "submodule not initialised" in (out.reason or "")
