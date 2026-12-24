"""B9e3ecdb39e: one verified whole-suite run settles the merged items its tree holds.

An agent cannot type a pass of a command gate, so a whole-suite run of a tree that holds N merged
items used to settle none of them (4 whole suites for 4 items). `gate run <merged item>
unit_tests` now looks for such a run in the LOG, and takes it only when ddflow can verify it
(measured, whole suite, passed, clean, same command, the item's merged commit inside its tree);
anything else covers nothing, and the claim of an agent is no input at all."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from conftest import run_cli
from helpers import git as _git
from whole_suite_asked import whole_suite_asked  # noqa: F401 -- autouse, by import

from ddflow.config import Config
from ddflow.core.model import fold
from ddflow.core.records import GateRecord
from ddflow.infra.log import EventLog
from ddflow.services import covering_run as COV
from ddflow.services import testscope as TSC
from ddflow.services.gates.evidence import digest

CMD = "pytest -q"


@pytest.fixture
def tree(tmp_path) -> NS:
    """A git history: base -> merged (the item's commit) -> later; and base -> other."""
    t = tmp_path / "repo"
    t.mkdir()
    _git(t, "init", "-q", "-b", "main")
    _git(t, "config", "user.email", "t@example.com")
    _git(t, "config", "user.name", "t")

    def commit(name: str) -> str:
        (t / f"{name}.txt").write_text(name)
        _git(t, "add", ".")
        _git(t, "commit", "-qm", name)
        return _git(t, "rev-parse", "HEAD")

    base = commit("base")
    other = commit("other")  # a commit that does not hold `merged`
    _git(t, "checkout", "-q", "-b", "side", base)
    merged = commit("merged")
    later = commit("later")
    return NS(path=t, base=base, other=other, merged=merged, later=later)


def _run(item: str, head: str, at: str, **over) -> NS:
    ev = {
        "scope": "full",
        "exit": 0,
        "command_digest": digest(CMD),
        "summary": ["2084 passed, 1 warning in 123.04s (0:02:03)"],
        "tree_sha": f"{head[:12]}+clean",
        "output_digest": "abc",
    }
    outcome = over.pop("outcome_", "passed")
    ev.update(over)
    rec = GateRecord("unit_tests", outcome, at, "", "", ev)
    return NS(id=item, gates={"unit_tests": rec})


def _find(tree, runs, *, limit=20, merged=None):
    cfg = Config()
    cfg.ci.covering_run_max = limit
    it = NS(id="T1", kind="task", merged_sha=tree.merged if merged is None else merged, gates={})
    st = NS(items={r.id: r for r in runs})
    return COV.covering_run(cfg, st, it, CMD, tree.path)


def test_a_verified_whole_suite_run_on_a_tree_holding_the_merge_covers_the_item(tree):
    found = _find(tree, [_run("T2", tree.later, "2026-11-21T01:00:00Z")])
    assert found is not None and found.item == "T2", found
    assert found.covered_by() == f"unit_tests full run {tree.later[:12]} of T2"
    assert found.evidence()["merged_sha"] == tree.merged


def test_the_covered_scope_names_the_run_in_the_gate_evidence(tree):
    cfg = Config()
    it = NS(id="T1", kind="task", merged_sha=tree.merged, gates={})
    st = NS(items={"T2": _run("T2", tree.later, "2026-11-21T01:00:00Z")})
    sc = TSC.unit_tests_scope(cfg, st, it, CMD, tree.path)
    ev = sc.evidence()
    assert sc.scope == "covered" and ev["scope"] == "covered", ev
    assert ev["covering_item"] == "T2" and ev["covering_tree_sha"].startswith(tree.later[:12])
    assert ev["covered_by"].startswith("unit_tests full run ")


@pytest.mark.parametrize(
    "over",
    [
        {"command_digest": ""},  # typed by hand: no run measured the command
        {"command_digest": "deadbeef00000000"},  # another command
        {"scope": "selected"},  # not the whole suite
        {"exit": 1},
        {"summary": []},  # no pytest ran
        {"summary": ["3 failed, 2081 passed in 120s"]},
        {"summary": ["1 error in 1s"]},
        {"tree_sha": "abcdef012345+dirty"},  # not a clean commit
        {"outcome_": "partial"},  # baseline-red or not: never a pass
    ],
    ids=[
        "typed",
        "other-command",
        "selected",
        "exit",
        "no-summary",
        "failed",
        "error",
        "dirty",
        "partial",
    ],
)
def test_a_run_ddflow_cannot_verify_covers_nothing(tree, over):
    assert _find(tree, [_run("T2", tree.later, "2026-11-21T01:00:00Z", **over)]) is None


def test_a_tree_that_does_not_hold_the_merged_commit_covers_nothing(tree):
    assert _find(tree, [_run("T3", tree.other, "2026-11-21T01:00:00Z")]) is None


def test_an_item_own_run_and_an_unmerged_item_are_not_covered(tree):
    own = _run("T1", tree.later, "2026-11-21T01:00:00Z")
    assert _find(tree, [own]) is None
    assert _find(tree, [_run("T2", tree.later, "t")], merged="") is None


def test_the_search_is_bounded_by_the_knob_and_zero_turns_it_off(tree):
    older = _run("T2", tree.later, "2026-11-21T01:00:00Z")
    newer = _run("T3", tree.other, "2026-11-21T02:00:00Z")  # newest first: does not hold it
    assert _find(tree, [older, newer], limit=2) is not None
    assert _find(tree, [older, newer], limit=1) is None  # the covering run is past the bound
    assert _find(tree, [older], limit=0) is None


@pytest.fixture(autouse=True)
def _a_person_records_by_hand(monkeypatch):
    monkeypatch.delenv("CLAUDECODE", raising=False)
    monkeypatch.delenv("DDFLOW_AGENT", raising=False)


def _claim_and_commit(repo: Path, item: str, name: str) -> Path:
    run_cli(repo, "task", "add", item, "--title", item)
    code, out, err = run_cli(repo, "--json", "claim", item)
    assert code == 0, out + err
    tree = Path(json.loads(out)["worktree"])
    (tree / name).write_text("x\n")
    _git(tree, "add", ".")
    _git(tree, "commit", "-qm", name)
    return tree


def test_gate_run_on_a_merged_item_is_settled_by_anothers_whole_suite_run(repo, tmp_path):
    """End to end: T2 ran the suite on a tree that holds T1's merge; T1's `gate run` records
    `passed` as covered by that run and does NOT start its own command."""
    marker = tmp_path / "ran.txt"
    run_cli(repo, "init")
    cfg = repo / ".ddflow" / "config.toml"
    cmd = f"sh -c 'echo ran >> {marker}; echo 3 passed in 0.1s'"
    cfg.write_text(cfg.read_text() + f'\n[gate.unit_tests]\ncommand = "{cmd}"\n')
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "cfg")
    _claim_and_commit(repo, "T1", "t1.txt")
    assert run_cli(repo, "merge", "T1")[0] == 0
    _claim_and_commit(repo, "T2", "t2.txt")  # branches after T1's merge: its tree holds it
    code, out, err = run_cli(repo, "gate", "run", "T2", "unit_tests")
    assert code == 0, out + err
    assert marker.read_text().count("ran") == 1
    code, out, err = run_cli(repo, "gate", "run", "T1", "unit_tests")
    assert code == 0, out + err
    rec = fold(EventLog(repo).read_all(), strict=False).items["T1"].gates["unit_tests"]
    assert rec.outcome == "passed" and rec.evidence["scope"] == "covered", rec.evidence
    assert rec.evidence["covering_item"] == "T2", rec.evidence
    assert marker.read_text().count("ran") == 1, "T1's gate run started its own suite"
