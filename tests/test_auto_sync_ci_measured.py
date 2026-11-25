"""The gate auto-sync does not move the tree under a ci that was just measured on it (B8331722da0).

`gate run unit_tests` synced main in first, which changed the tree the ci gate had measured, so
unit_tests refused "the ci gate is partial: the whole suite has not passed on this tree" and ci had
to be run again. A ci outcome (passed or a baseline-red partial) recorded for exactly this tree is
what the next gate reads, so the sync waits until a gate needs a fresh one.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli
from test_auto_sync_main import ME, _claimed, _git, _land

from ddflow.api.gates._autosync import before_gate
from ddflow.api.lifecycle.sync import auto_sync  # noqa: F401
from ddflow.config import Config
from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.services import gates as G


def _item(repo):
    return fold(EventLog(repo).read_all(), strict=False).items["T1"]


def _record_ci(repo, wt, outcome: str) -> None:
    code, out, err = run_cli(
        repo,
        "gate",
        "record",
        "T1",
        "ci",
        "--outcome",
        outcome,
        "--reason" if outcome != "passed" else "--evidence",
        "baseline-red" if outcome != "passed" else "ran it",
        agent=ME,
    )
    assert code == 0, out + err


def test_unit_tests_does_not_sync_over_a_ci_measured_on_this_tree(repo):
    wt = _claimed(repo)
    _record_ci(repo, wt, "partial")
    ev = _item(repo).gates["ci"].evidence or {}
    assert str(ev.get("tree_sha", "")).startswith(G.tree_identity(wt)[:12]), ev
    _land(repo, "src/a.py")
    out = before_gate(repo, Config.load(repo), _item(repo), "T1", "unit_tests", ME, wt)
    assert out is None
    assert not (wt / "src" / "a.py").exists(), "the tree moved under the measured ci"


def test_ci_itself_still_syncs_first(repo):
    wt = _claimed(repo)
    _record_ci(repo, wt, "partial")
    _land(repo, "src/a.py")
    before_gate(repo, Config.load(repo), _item(repo), "T1", "ci", ME, wt)
    assert (wt / "src" / "a.py").exists()


def test_unit_tests_syncs_when_no_ci_was_measured_here(repo):
    wt = _claimed(repo)
    _land(repo, "src/a.py")
    before_gate(repo, Config.load(repo), _item(repo), "T1", "unit_tests", ME, wt)
    assert (wt / "src" / "a.py").exists()


def test_a_ci_measured_on_a_clean_tree_does_not_hold_for_a_dirty_one(repo):
    from ddflow.api.gates._autosync import _ci_measured_here

    wt = _claimed(repo)
    _record_ci(repo, wt, "partial")
    assert _ci_measured_here(_item(repo), wt)
    (wt / "stray.txt").write_text("x\n")
    _git(wt, "add", "stray.txt")
    assert not _ci_measured_here(_item(repo), wt)


def test_a_ci_recorded_on_a_dirty_tree_is_never_measured_here(repo, monkeypatch):
    """A `+dirty` identity says nothing about which uncommitted edits were tested."""
    from types import SimpleNamespace

    from ddflow.api.gates import _autosync

    monkeypatch.setattr(_autosync.G, "tree_identity", lambda _cwd: "abc123+dirty")
    rec = SimpleNamespace(outcome="partial", evidence={"tree_sha": "abc123+dirty"})
    it = SimpleNamespace(gates={"ci": rec})
    assert not _autosync._ci_measured_here(it, None)
