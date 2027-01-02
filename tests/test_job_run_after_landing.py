"""After a landing, the lane that merged runs its job without claiming again
(B-jobrun-complete-not-claimed-after-merge).

Trial 19: `job run '... ddflow complete ...'` was refused because the merge had released the
lease, and the advised re-claim recorded `item.reworked`, which reset every gate of a change that
had already landed.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from _templates import installed_project
from conftest import run_cli
from helpers import git, requires_no_check

from ddflow.infra.log import EventLog


@pytest.fixture
def landed(tmp_path, monkeypatch) -> Path:
    """T1 claimed, worked and merged by `lane`; not completed."""
    monkeypatch.delenv("DDFLOW_AGENT", raising=False)
    repo = installed_project(
        tmp_path / "p", ["task", "add", "T1", "--title", "t", "--globs", "a.py"]
    )
    requires_no_check(repo)
    git(repo, "add", ".ddflow")
    git(repo, "commit", "-qm", "chore: adopt", "--allow-empty")
    code, out, err = run_cli(repo, "--json", "claim", "T1", agent="lane")
    assert code == 0, out + err
    tree = Path(json.loads(out)["worktree"])
    (tree / "a.py").write_text("a = 1\n")
    git(tree, "add", "a.py")
    git(tree, "commit", "-qm", "work")
    code, out, err = run_cli(repo, "merge", "T1", agent="lane")
    assert code == 0, out + err
    return repo


def _kinds(repo: Path) -> list[str]:
    return [e.kind for e in EventLog(repo, "reader").read_all() if e.subject == "T1"]


def test_the_merging_lane_runs_its_completing_job_without_a_claim(landed):
    code, out, err = run_cli(landed, "job", "run", "T1", "ddflow complete T1", agent="lane")

    assert code == 0, out + err
    assert "item.reworked" not in _kinds(landed) and "lease.acquired" not in _kinds(landed)[-2:]


def test_another_agent_is_refused_and_not_told_to_claim_it(landed):
    code, out, err = run_cli(landed, "job", "run", "T1", "true", agent="other")

    said = out + err
    assert code == 3 and "merged" in said and "ddflow complete T1" in said, said
    assert "ddflow claim T1` first" not in said, said


def test_an_item_not_landed_still_needs_the_claim(landed):
    assert run_cli(landed, "task", "add", "T2", "--title", "u", "--globs", "b.py")[0] == 0

    code, out, err = run_cli(landed, "job", "run", "T2", "true", agent="lane")

    assert code == 3 and "ddflow claim T2` first" in out + err, out + err


def test_an_item_with_resources_is_told_the_claim_that_keeps_the_landing(landed):
    """Resources are taken by a claim only; one that binds no tree reopens nothing."""
    assert run_cli(landed, "update", "T1", "--resources", "gpu:1")[0] == 0

    code, out, err = run_cli(landed, "job", "run", "T1", "true", agent="lane")
    said = out + err
    assert code == 3 and "ddflow claim T1 --no-worktree" in said, said

    code, out, err = run_cli(landed, "claim", "T1", "--no-worktree", agent="lane")
    assert code == 0, out + err
    code, out, err = run_cli(landed, "job", "run", "T1", "true", agent="lane")
    assert code == 0, out + err
    assert "item.reworked" not in _kinds(landed)
