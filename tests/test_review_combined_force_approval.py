"""Regression tests for bug Bea2c015b5e."""

from __future__ import annotations

import json
import stat
import sys
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli
from helpers import git as _git

import ddflow.api.review as api
from ddflow.core.model import fold
from ddflow.infra.log import EventLog

GATES = "rubber_duck,critic"


def _calls(seen: Path) -> int:
    return seen.read_text().count("call")


def _fake_reviewer(tmp_path: Path, seen: Path | None = None) -> Path:
    reviewer = tmp_path / "fake-reviewer"
    logging = f"printf 'call\\n' >> '{seen}'\n" if seen is not None else ""
    reviewer.write_text(f"#!/bin/sh\ncat >/dev/null\n{logging}echo 'STATUS: NO FINDINGS'\n")
    reviewer.chmod(reviewer.stat().st_mode | stat.S_IXUSR)
    return reviewer


def _advance_x(repo: Path, message: str) -> None:
    (repo / "x.py").write_text("x = 1\ny = 3\n")
    _git(repo, "add", "x.py")
    _git(repo, "commit", "-qm", message)


def _commit_main_and_merge(repo: Path, tree: Path, path: str, message: str) -> None:
    _git(repo, "add", path)
    _git(repo, "commit", "-qm", message)
    _git(tree, "merge", "-q", "--no-edit", "main")


def _setup(repo: Path, tmp_path: Path, under: int = 1, on_exceed: str = "refuse") -> Path:
    seen = tmp_path / "reviewer-calls"
    reviewer = _fake_reviewer(tmp_path, seen)
    run_cli(repo, "init")
    (repo / ".ddflow" / "config.toml").write_text(
        "[worktree]\nenabled = false\n"
        f'[review]\nmax_rounds = 1\ncombined_under_lines = {under}\non_exceed = "{on_exceed}"\n'
        f'[[reviewer]]\nname = "fake"\nkind = "command"\ncommand = "{reviewer}"\n'
        'model = "gemini-2.5-pro"\nhedge = 1\ngates = ["critic", "rubber_duck"]\n'
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "ddflow")
    run_cli(repo, "task", "add", "T1", "--title", "add files", "--globs", "*.py")
    _git(repo, "checkout", "-q", "-b", "feat")
    (repo / "x.py").write_text("x = 1\ny = 2\n")
    _git(repo, "add", "x.py")
    _git(repo, "commit", "-qm", "work")
    return seen


def _item(repo: Path):
    return fold(EventLog(repo, "probe").read_all(), strict=False).items["T1"]


def _forced_review(
    repo: Path,
    reason: str,
    approval: str = "",
    agent: str = "bot",
    gate: str = GATES,
    **extra,
):
    return api.review(
        repo,
        gate=gate,
        item="T1",
        branch="feat",
        force=True,
        reason=reason,
        approval=approval,
        agent=agent,
        **extra,
    )


def _approval(repo: Path, **extra) -> str:
    out = _forced_review(repo, "combined re-review after main moved", approval="request", **extra)
    assert out.exit == 3, out.reason
    code, pending, err = run_cli(repo, "--json", "approvals", "pending")
    assert code == 0, err
    rows = json.loads(pending)["approvals_pending"]
    assert len(rows) == 1, rows
    row = rows[0]
    code, _out, err = run_cli(
        repo, "approvals", "approve", row["id"], "--digest", row["digest"][:12]
    )
    assert code == 0, err
    return row["id"]


@pytest.mark.parametrize("under", [0, 1])
def test_combined_forced_round_spends_one_approval_for_all_gates(repo, tmp_path, under):
    """Bea2c015b5e: one forced combined round must not ask for a second approval."""
    seen = _setup(repo, tmp_path, under)
    first = api.review(repo, gate=GATES, item="T1", branch="feat")
    assert first.exit == 0, first.reason
    for gate in GATES.split(","):
        assert _item(repo).gates[gate].evidence["excluded_paths"] == []
    _advance_x(repo, "new work")
    approval = _approval(repo)
    calls_before = _calls(seen)

    out = _forced_review(repo, "combined re-review after main moved", approval)

    assert out.exit == 0, out.reason
    assert _calls(seen) == calls_before + 1
    it = _item(repo)
    for gate in GATES.split(","):
        evidence = it.gates[gate].evidence
        assert evidence["rounds"] == 2
        assert set(evidence["combined_gates"]) == set(GATES.split(","))
        assert approval in evidence["budget_forced"]

    replay = _forced_review(repo, "an unapproved extra round", approval)
    assert replay.exit == 3
    assert "request a new approval" in replay.reason
    assert _calls(seen) == calls_before + 1


def test_zero_text_line_forced_round_spends_one_approval(repo, tmp_path, monkeypatch):
    """A measured zero-line change still needs one combined approval, not one per gate."""
    seen = _setup(repo, tmp_path)
    first = api.review(repo, gate=GATES, item="T1", branch="feat")
    assert first.exit == 0, first.reason
    monkeypatch.setattr(api.run, "_changed_lines", lambda *_args: 0)
    _git(repo, "mv", "x.py", "renamed.py")
    _git(repo, "commit", "-qm", "pure rename")
    approval = _approval(repo)
    calls_before = _calls(seen)

    out = _forced_review(repo, "approved pure-rename verification", approval)

    assert out.exit == 0, out.reason
    assert _calls(seen) == calls_before + 1
    for gate in GATES.split(","):
        assert set(_item(repo).gates[gate].evidence["combined_gates"]) == set(GATES.split(","))


def test_mixed_round_counts_do_not_reuse_first_in_budget_gate(repo, tmp_path):
    """An in-budget first gate must not repeatedly authorize its capped sibling."""
    seen = _setup(repo, tmp_path)
    first = api.review(repo, gate="critic", item="T1", branch="feat")
    assert first.exit == 0, first.reason
    _advance_x(repo, "new work for mixed rounds")
    approval = _approval(repo)
    calls_before = _calls(seen)

    out = _forced_review(repo, "one capped gate, one in-budget gate", approval)

    assert out.exit == 0, out.reason
    assert _calls(seen) == calls_before + 1
    it = _item(repo)
    rubber = it.gates["rubber_duck"].evidence
    critic = it.gates["critic"].evidence
    assert set(rubber["combined_gates"]) == set(GATES.split(","))
    assert approval in rubber["budget_forced"]
    assert approval in critic["budget_forced"]

    replay = _forced_review(repo, "one capped gate, one in-budget gate", approval)
    assert replay.exit == 3
    assert _calls(seen) == calls_before + 1


def test_unapproved_agent_force_cannot_combine_past_cap(repo, tmp_path):
    """c52b846203c92017: an unapproved mixed-budget attempt is atomic."""
    seen = _setup(repo, tmp_path, under=150)
    first = api.review(repo, gate="critic", item="T1", branch="feat")
    assert first.exit == 0, first.reason
    _advance_x(repo, "new work for the unapproved force")
    calls_before = _calls(seen)

    out = _forced_review(repo, "agent has no operator approval")

    assert out.exit == 3
    assert _calls(seen) == calls_before, (out.reason, out.data)
    it = _item(repo)
    assert it.gates["critic"].evidence["rounds"] == 1
    assert "rubber_duck" not in it.gates


def test_warn_mode_keeps_combining_past_cap(repo, tmp_path):
    """An explicit warning policy never blocks the cheaper combined ordinary review."""
    seen = _setup(repo, tmp_path, under=150, on_exceed="warn")
    first = api.review(repo, gate=GATES, item="T1", branch="feat")
    assert first.exit == 0, first.reason
    _advance_x(repo, "new work under warn mode")

    out = api.review(repo, gate=GATES, item="T1", branch="feat")

    assert out.exit == 0, out.reason
    assert _calls(seen) == 2
    for gate in GATES.split(","):
        assert set(_item(repo).gates[gate].evidence["combined_gates"]) == set(GATES.split(","))


def test_blob_backed_exclusions_fail_closed_when_unreadable(repo, monkeypatch):
    """Exclusion evidence is read as a blob, never as the stub's dictionary keys."""
    from ddflow.config import Config
    from ddflow.core import blobref as blobs
    from ddflow.infra.blobstore import BlobStore

    seen = ["default.toml"]
    monkeypatch.setattr(api.triaging, "_moved_paths", lambda *_args: seen)
    raw = blobs.body(seen)
    ref = blobs.address(raw)
    BlobStore(repo).put(ref, raw)
    it = NS(tags=[])
    cfg = Config.load(repo)
    evidence = {"excluded_paths": {blobs.KEY: ref, "bytes": len(raw)}}
    assert api.triaging._filtered_moved(repo, it, None, evidence, cfg) == []

    missing = blobs.address(b'["missing.json"]')
    unreadable = {"excluded_paths": {blobs.KEY: missing}}
    assert api.triaging._filtered_moved(repo, it, None, unreadable, cfg) == seen

    # A glob added after a legacy round must not redefine what that round reviewed.
    monkeypatch.setattr(api.triaging.REX, "patterns", lambda *_a, **_k: (["default.toml"], []))
    assert api.triaging._filtered_moved(repo, it, None, {}, cfg) == seen


@pytest.mark.parametrize("gates", ["critic,rubber_duck", "rubber_duck,critic"])
def test_approved_forced_delta_spends_one_approval_for_all_gates(repo, tmp_path, gates):
    """B9b814e16c8: an approved multi-gate delta is one combined, single-use round."""
    seen = _setup(repo, tmp_path)
    first = api.review(repo, gate=gates, item="T1", branch="feat")
    assert first.exit == 0, first.reason
    _advance_x(repo, "new work for the approved delta")
    approval = _approval(repo, gate=gates, delta=True)
    calls_before = _calls(seen)

    out = _forced_review(repo, "combined approved delta", approval, gate=gates, delta=True)

    assert out.exit == 0, out.reason
    assert _calls(seen) == calls_before + 1
    for gate in gates.split(","):
        evidence = _item(repo).gates[gate].evidence
        assert evidence["review_kind"] == "full"
        assert evidence["rounds"] == 2
        assert set(evidence["combined_gates"]) == set(gates.split(","))
        assert approval in evidence["budget_forced"]

    replay = _forced_review(repo, "an unapproved extra delta", approval, gate=gates, delta=True)
    assert replay.exit == 3
    assert "request a new approval" in replay.reason
    assert _calls(seen) == calls_before + 1


@pytest.mark.parametrize("delta", [False, True])
@pytest.mark.parametrize("under", [0, 1])
def test_an_approved_round_over_a_high_risk_file_is_not_combined(repo, tmp_path, under, delta):
    """Q168f14431a: high-risk files always get a review for each gate, whatever the size of the change
    and whoever approved the round (Bf9a9fe4848)."""
    _setup(repo, tmp_path, under=under)
    first = api.review(repo, gate=GATES, item="T1", branch="feat")
    assert first.exit == 0, first.reason
    (repo / "write_guard.py").write_text("".join(f"g{n} = {n}\n" for n in range(50)))
    _git(repo, "add", "write_guard.py")
    _git(repo, "commit", "-qm", "a guard")
    extra = {"delta": True} if delta else {}
    approval = _approval(repo, **extra)
    rounds = len(_item(repo).gate_history)
    out = _forced_review(repo, "an approved round", approval, **extra)

    def new():
        runs = [r for r in _item(repo).gate_history[rounds:] if r.outcome != "started"]
        assert not any("combined_gates" in (r.evidence or {}) for r in runs), runs
        return sorted((r.gate, r.outcome) for r in runs)

    # Two reviews need two approvals: this one's gate ran, the other says that it needs its own.
    [(ran, outcome)] = new()
    assert outcome == "passed" and out.exit == 3 and "request a new approval" in out.reason
    [other] = {"critic", "rubber_duck"} - {ran}
    second = _approval(repo, gate=other, **extra)
    out = _forced_review(repo, "its own round", second, gate=other, **extra)
    assert out.exit == 0, out.reason
    assert new() == [("critic", "passed"), ("rubber_duck", "passed")]


def test_forced_delta_stays_gate_by_gate(repo, tmp_path):
    """A person's forced round never turns an explicit delta into a combined full round."""
    seen = _setup(repo, tmp_path)
    first = api.review(repo, gate=GATES, item="T1", branch="feat")
    assert first.exit == 0, first.reason
    _advance_x(repo, "new work for the delta")
    calls_before = _calls(seen)

    out = _forced_review(repo, "explicit delta scope", agent="", delta=True)

    assert out.exit == 0, out.reason
    assert _calls(seen) == calls_before + 2
    it = _item(repo)
    for gate in GATES.split(","):
        evidence = it.gates[gate].evidence
        assert evidence["review_kind"] == "delta"
        assert "combined_gates" not in evidence


@pytest.mark.parametrize("exclusion", ["pin", "pin-untouched", "glob"])
def test_excluded_only_merge_keeps_review_fresh(repo, tmp_path, monkeypatch, exclusion):
    """Bea2c015b5e: excluded content was never review-covered; real source changes stale it."""
    monkeypatch.delenv("PYTEST_XDIST_WORKER", raising=False)  # isolated fixture repo is safe
    from ddflow.api import lifecycle
    from ddflow.infra import worktree as worktrees

    reviewer = _fake_reviewer(tmp_path)
    run_cli(repo, "init")
    exclude_globs = 'exclude_globs = ["default.toml"]\n' if exclusion == "glob" else ""
    (repo / ".ddflow" / "config.toml").write_text(
        f"[worktree]\nenabled = true\n[review]\nmax_rounds = 1\n{exclude_globs}"
        f'[[reviewer]]\nname = "fake"\nkind = "command"\ncommand = "{reviewer}"\n'
        'model = "gemini-2.5-pro"\ngates = ["critic"]\n'
    )
    if exclusion.startswith("pin"):
        (repo / ".ddflow" / "pins.toml").write_text(
            '[[pin]]\nname = "default"\nfiles = ["default.toml"]\n'
            'check = ["sh", "-c", "grep -q \'^value = 1$\' default.toml"]\n'
            'regen = ["sh", "-c", "printf \'value = 1\\n\' > default.toml"]\n'
        )
    if exclusion == "pin-untouched":
        (repo / "default.toml").write_text("value = 0\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "ddflow")
    run_cli(repo, "task", "add", "T1", "--title", "add own.py", "--globs", "own.py")
    claimed = lifecycle.claim(repo, "T1", agent="test-author")
    assert claimed.ok, claimed.reason
    it = _item(repo)
    tree = worktrees.load_path(repo, it.worktree)
    if exclusion != "pin-untouched":
        (tree / "default.toml").write_text("value = 0\n")
    (tree / "own.py").write_text("x = 1\n")
    _git(tree, "add", "-A")
    _git(tree, "commit", "-qm", "T1: item work and pin setup")
    first = api.review(repo, gate="critic", item="T1", called_from=tree)
    assert first.exit == 0, first.reason
    evidence = _item(repo).gates["critic"].evidence
    if exclusion == "pin-untouched":
        assert "own.py" in evidence["reviewed_paths"]
        assert evidence["excluded_paths"] == []  # no pin appeared in the item's own diff
    else:
        assert "default.toml" in evidence["reviewed_paths"]  # measured, but excluded from input
        assert "default.toml" in evidence.get("excluded_paths", []), sorted(evidence)

    _git(repo, "merge", "-q", "--no-edit", it.branch)
    if exclusion.startswith("pin"):
        code, out, err = run_cli(repo, "pins", "regenerate", "--only", "default")
        assert code == 0, out + err
    else:
        (repo / "default.toml").write_text("value = 1\n")
    assert (repo / "default.toml").read_text() == "value = 1\n"
    _commit_main_and_merge(repo, tree, "default.toml", "regenerate pin on main")

    from ddflow.config import Config

    st = fold(EventLog(repo, "probe").read_all(), strict=False)
    assert api.reviewed_other_tree(repo, Config.load(tree), st, "T1", "critic") == ""

    if exclusion == "glob":
        # Current config no longer excludes the old pin and newly excludes real source.
        # The recorded round, not today's knobs, decides both comparisons.
        (tree / ".ddflow" / "local").mkdir(exist_ok=True)
        (tree / ".ddflow" / "local" / "config.toml").write_text(
            '[review]\nexclude_globs = ["own.py"]\n'
        )
        (repo / "default.toml").write_text("value = 2\n")
        _commit_main_and_merge(
            repo, tree, "default.toml", "regenerate excluded content after config drift"
        )
        assert api.reviewed_other_tree(repo, Config.load(tree), st, "T1", "critic") == ""

    (repo / "own.py").write_text("x = 2\n")
    _commit_main_and_merge(repo, tree, "own.py", "change reviewed source on main")
    stale = api.reviewed_other_tree(repo, Config.load(tree), st, "T1", "critic")
    assert "own.py" in stale
    assert "default.toml" not in stale
