"""Post-merge triage reads the recorded review after a rework clears current gates (B11c195a4bd)."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_review_triage import _setup, _state

import ddflow.api.review as api
import ddflow.api.review_findings as findings
from ddflow.infra.log import EventLog

OK = 0


def _commit_all(repo: Path) -> str:
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(repo), "commit", "-qm", "land work"],
        check=True,
        capture_output=True,
    )
    return subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def test_post_merge_rework_triages_the_actual_recorded_findings(repo, tmp_path):
    """The merge, commit review, rework and hand-recorded partial reproduce the lost rows."""
    _setup(repo, tmp_path)
    log = EventLog(repo)
    head = _commit_all(repo)
    log.append("worktree.merged", "T1", {"sha": head, "branch_head": head})
    reviewed = api.review(repo, gate="critic", item="T1", commit=head, full=True)
    assert reviewed.data["outcome"] == "failed", reviewed.reason
    recorded = _state(repo).gates["critic"].evidence["chunk_findings"]
    digests = [finding["digest"] for finding in recorded]

    log.append("item.reworked", "T1", {"sha": head})
    log.append(
        "gate.partial",
        "T1",
        {"gate": "critic", "reason": "hand-recorded coverage gap after the merge"},
    )
    assert "chunk_findings" not in _state(repo).gates["critic"].evidence

    shown = findings.show(repo, "T1", gate="critic")
    assert shown.exit == OK, shown.reason
    assert [row["digest"] for row in shown.data["findings"]["critic"]] == digests

    first = api.triage(
        repo,
        "T1",
        gate="critic",
        finding=1,
        verdict="refuted",
        probe="post-merge read-only probe: the first finding is false",
    )
    second = api.triage(
        repo,
        "T1",
        gate="critic",
        finding=2,
        verdict="refuted",
        probe="post-merge read-only probe: the second finding is false",
    )
    assert first.exit == OK, first.reason
    assert second.exit == OK, second.reason
    assert second.data["counts"] == {
        "findings": 2,
        "refuted": 2,
        "confirmed": 0,
        "untriaged": 0,
    }

    triaged = [event for event in log.read_all() if event.kind == "review.triaged"]
    assert [(event.data["finding"], event.data["digest"]) for event in triaged] == [
        (1, digests[0]),
        (2, digests[1]),
    ]
    assert all(event.data["verdict"] == "refuted" and event.data["probe"] for event in triaged)
    assert not [event for event in log.read_all() if event.kind == "bug.invalid"]
