"""Bd6e420f545: `merge` accepted a ci gate recorded `partial` at an old head while the branch
had moved on, so lint-failing code reached main. A recorded ci / unit_tests outcome (passed or
partial) now has to describe the branch head being merged, or only files the item did not
change differ; else the merge is refused naming the gates and the rerun command."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli
from helpers import git as _git

from ddflow.infra.log import EventLog


def _setup(repo: Path) -> None:
    run_cli(repo, "init")
    (repo / ".ddflow" / "config.toml").write_text(
        '[worktree]\nenabled = false\n[gates]\nrequired = ["implement", "merge"]\n'
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "ddflow")
    run_cli(repo, "task", "add", "T1", "--title", "t", "--globs", "*.py")
    _git(repo, "checkout", "-q", "-b", "feat")
    (repo / "x.py").write_text("x = 1\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "work")


def _head(repo: Path) -> str:
    return _git(repo, "rev-parse", "HEAD").strip()


def _record(repo: Path, gate: str, head: str, kind: str = "gate.partial") -> None:
    EventLog(repo, "ddflow-gate-run").append(
        kind,
        "T1",
        {
            "gate": gate,
            "by": "ddflow",
            "reason": "baseline-red",
            "evidence": {"ran_in": {"head": head}},
        },
    )


def _commit(repo: Path, name: str, text: str) -> None:
    (repo / name).write_text(text)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", f"edit {name}")


def test_a_partial_ci_at_an_old_head_is_refused_naming_gate_and_rerun(repo):
    _setup(repo)
    _record(repo, "ci", _head(repo))
    _commit(repo, "x.py", "x = 2\n")
    code, out, err = run_cli(repo, "merge", "T1", "--branch", "feat")
    text = out + err
    assert code == 3, text
    assert (
        "ci" in text and "ddflow gate run T1 ci" in text and "evidence is stale" in text.lower()
    ), text


def test_a_passed_unit_tests_at_an_old_head_is_refused_too(repo):
    _setup(repo)
    _record(repo, "unit_tests", _head(repo), kind="gate.passed")
    _commit(repo, "x.py", "x = 2\n")
    code, out, err = run_cli(repo, "merge", "T1", "--branch", "feat")
    assert code == 3 and "ddflow gate run T1 unit_tests" in out + err, out + err


def test_a_baseline_red_partial_at_the_same_head_is_accepted(repo):
    _setup(repo)
    _record(repo, "ci", _head(repo))
    code, out, err = run_cli(repo, "merge", "T1", "--branch", "feat", "--allow-dirty")
    assert "evidence is stale" not in (out + err).lower(), out + err
    assert code == 0, out + err


def test_the_check_can_be_turned_off(repo):
    _setup(repo)
    with (repo / ".ddflow" / "config.toml").open("a") as fh:
        fh.write('[merge]\nstale_gate_evidence = "off"\n')
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "cfg")
    _record(repo, "ci", _head(repo))
    _commit(repo, "x.py", "x = 2\n")
    code, out, err = run_cli(repo, "merge", "T1", "--branch", "feat", "--allow-dirty")
    assert "evidence is stale" not in (out + err).lower(), out + err
    assert code == 0 and "unknown" not in (out + err).lower(), out + err


def test_a_head_that_only_gained_the_bases_files_leaves_the_evidence_standing(repo):
    from ddflow.services.gates.stale_head import moved_since

    _setup(repo)
    tested = _head(repo)
    _git(repo, "checkout", "-q", "main")
    _commit(repo, "y.py", "y = 1\n")
    _git(repo, "checkout", "-q", "feat")
    _git(repo, "merge", "-q", "--no-edit", "main")
    assert not moved_since(repo, tested, _head(repo), "main")
    _commit(repo, "x.py", "x = 3\n")
    assert moved_since(repo, tested, _head(repo), "main")


def test_fresh_gates_names_which_gates_are_checked(repo):
    _setup(repo)
    with (repo / ".ddflow" / "config.toml").open("a") as fh:
        fh.write('[merge]\nfresh_gates = ["unit_tests"]\n')
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "cfg")
    _record(repo, "ci", _head(repo))
    _commit(repo, "x.py", "x = 2\n")
    code, out, err = run_cli(repo, "merge", "T1", "--branch", "feat", "--allow-dirty")
    assert code == 0 and "evidence is stale" not in (out + err).lower(), out + err
    _record(repo, "unit_tests", _head(repo))
    _commit(repo, "x.py", "x = 3\n")
    code, out, err = run_cli(repo, "merge", "T1", "--branch", "feat", "--allow-dirty")
    assert code == 3 and "ddflow gate run T1 unit_tests" in out + err, out + err


def test_a_file_the_item_added_then_removed_still_counts_as_its_own(repo):
    from ddflow.services.gates.stale_head import moved_since

    _setup(repo)
    _commit(repo, "helper.py", "h = 1\n")
    tested = _head(repo)
    _git(repo, "rm", "-q", "helper.py")
    _git(repo, "commit", "-qm", "drop helper")
    assert moved_since(repo, tested, _head(repo), "main")


def test_a_file_added_only_in_a_merge_commit_counts_as_the_items(repo):
    from ddflow.services.gates.stale_head import moved_since

    _setup(repo)
    tested = _head(repo)
    _git(repo, "checkout", "-q", "main")
    _commit(repo, "y.py", "y = 1\n")
    _git(repo, "checkout", "-q", "feat")
    _git(repo, "merge", "-q", "--no-commit", "--no-ff", "main")
    (repo / "evil.py").write_text("e = 1\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "merge with an extra file")
    assert moved_since(repo, tested, _head(repo), "main")


def test_the_refusal_reads_the_branch_that_will_land_not_the_one_named(repo):
    """A tree-less item has no `it.branch`: the check must use the resolved landing branch."""
    from ddflow.api._base import _load
    from ddflow.api.lifecycle.merge_landing import _stale_gate_refusal
    from ddflow.infra import worktree as W

    _setup(repo)
    run_cli(repo, "claim", "T1", "--no-worktree")
    _record(repo, "ci", _head(repo))
    _commit(repo, "x.py", "x = 2\n")
    _log, cfg, st = _load(repo, "")
    assert st.items["T1"].branch == ""
    wt = W.Worktree(item="T1", path=repo, branch="feat", base="main")
    refusal = _stale_gate_refusal(repo, cfg, st, "T1", wt)
    assert refusal is not None and "ddflow gate run T1 ci" in refusal.reason, refusal
