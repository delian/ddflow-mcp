"""D-merge-refuses-unrun-checks (B-merge-lands-over-failed-gate): `ddflow merge` landed an item
whose unit_tests had failed, or whose ci could not run, and its warning did not name ci."""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from _templates import installed_project
from conftest import run_cli
from helpers import git as _git

from ddflow.core.handlers.asks import asks_of
from ddflow.core.model import fold
from ddflow.infra.log import EventLog

PIPELINE = '["implement", "ci", "unit_tests", "merge"]'


@pytest.fixture(autouse=True)
def _the_shipped_default(monkeypatch):
    monkeypatch.delenv("DDFLOW_MERGE_UNRUN_CHECKS", raising=False)


def _setup(repo: Path, *, merge: str = "", gates: str = "", file: str = "x.py") -> None:
    """T1, claimed by `bot`, with one commit on its branch."""
    installed_project(repo)
    (repo / ".ddflow" / "config.toml").write_text(
        f"[gates]\ntask_pipeline = {PIPELINE}\n{gates}\n[merge]\n{merge}\n"
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "ddflow")
    run_cli(repo, "task", "add", "T1", "--title", "t", "--globs", file)
    code, out, err = run_cli(repo, "--json", "claim", "T1", agent="bot")
    assert code == 0, out + err
    tree = Path(json.loads(out)["worktree"])
    (tree / file).write_text("x = 1\n")
    _git(tree, "add", file)
    _git(tree, "commit", "-qm", "work")


def _record(repo: Path, **outcomes: str) -> None:
    """What `ddflow gate run` records: an agent may not type a pass."""
    log = EventLog(repo, "ddflow-gate-run")
    for gate, outcome in outcomes.items():
        log.append(f"gate.{outcome}", "T1", {"gate": gate, "by": "ddflow", "reason": "said so"})


def _merge(repo: Path, *more: str) -> tuple[int, str]:
    code, out, err = run_cli(repo, "merge", "T1", *more, agent="bot")
    return code, out + err


def _landed(repo: Path) -> bool:
    return any(e.kind == "worktree.merged" for e in EventLog(repo).read_all())


@pytest.mark.parametrize(
    ("ci", "unit_tests", "named"),
    [
        ("passed", "failed", "unit_tests failed"),
        ("unavailable", "passed", "ci unavailable"),
        ("", "passed", "ci not run"),
        ("passed", "unavailable", "unit_tests unavailable"),
        ("passed", "", "unit_tests not run"),
    ],
)
def test_a_check_without_a_good_result_refuses_the_merge(repo, ci, unit_tests, named):
    _setup(repo)
    _record(repo, **{g: o for g, o in (("ci", ci), ("unit_tests", unit_tests)) if o})
    code, said = _merge(repo)
    gate = named.split()[0]
    assert code == 3 and named in said, said
    assert f"ddflow gate run T1 {gate}" in said and "--force" in said, said
    assert "--outcome" not in said, "no advice to record a result by hand"
    assert not _landed(repo)


@pytest.mark.parametrize("outcome", ["passed", "partial"])
def test_a_check_that_ran_lands(repo, outcome):
    _setup(repo)
    _record(repo, ci=outcome, unit_tests="passed")
    code, said = _merge(repo)
    assert code == 0 and _landed(repo), said
    assert ("ci=partial" in said) == (outcome == "partial"), said


def test_warn_lands_a_check_that_never_ran_and_names_ci(repo):
    _setup(repo, merge='unrun_checks = "warn"')
    _record(repo, unit_tests="passed")
    code, said = _merge(repo)
    assert code == 0 and "ci=not run" in said, said


def test_warn_still_refuses_a_failed_check(repo):
    _setup(repo, merge='unrun_checks = "warn"')
    _record(repo, ci="passed", unit_tests="failed")
    assert _merge(repo)[0] == 3 and not _landed(repo)


def test_a_project_can_name_no_check(repo):
    _setup(repo, gates="merge_blocked_by_failed = []")
    _record(repo, unit_tests="failed")
    code, said = _merge(repo)
    assert code == 0, said


def test_a_documents_only_item_owes_no_check(repo):
    _setup(repo, file="notes.md")
    code, said = _merge(repo)
    assert code == 0 and _landed(repo), said


def test_an_operators_approval_lands_it_and_the_record_names_the_check(repo):
    _setup(repo)
    _record(repo, ci="unavailable", unit_tests="passed")
    code, said = _merge(repo, "--force", "--approval", "request")
    assert code == 3, said
    ask = re.search(r"(Q[0-9a-f]+)", said).group(1)
    asked = asks_of(fold(EventLog(repo).read_all(), strict=False))[ask]
    code, out, err = run_cli(repo, "approvals", "approve", ask, "--digest", asked["digest"][:12])
    assert code == 0, out + err
    code, said = _merge(repo, "--force", "--approval", ask)
    assert code == 0 and _landed(repo), said
    (forced,) = [e for e in EventLog(repo).read_all() if e.kind == "merge.forced"]
    assert "ci=unavailable" in json.dumps(forced.data["unmet_gates"])


def test_an_approval_of_one_state_does_not_cover_another(repo):
    _setup(repo)
    _record(repo, ci="unavailable", unit_tests="passed")
    _code, said = _merge(repo, "--force", "--approval", "request")
    ask = re.search(r"(Q[0-9a-f]+)", said).group(1)
    asked = asks_of(fold(EventLog(repo).read_all(), strict=False))[ask]
    run_cli(repo, "approvals", "approve", ask, "--digest", asked["digest"][:12])
    _record(repo, ci="failed")
    code, said = _merge(repo, "--force", "--approval", ask)
    assert code == 3 and not _landed(repo), said
