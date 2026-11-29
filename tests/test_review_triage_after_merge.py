"""Post-merge triage reads the recorded review after a rework clears current gates (B11c195a4bd)."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from helpers import git as _git

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_review_triage import _full_review, _setup, _state

import ddflow.api.review as api
import ddflow.api.review_findings as findings
from ddflow.core import blobref as B
from ddflow.infra.log import EventLog
from ddflow.services import logblobs as LB

OK = 0


def _commit_all(repo: Path) -> str:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "land work")
    return _git(repo, "rev-parse", "HEAD")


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
        probe="post-merge read-only probe, ran `git show HEAD`: the first finding is false",
    )
    second = api.triage(
        repo,
        "T1",
        gate="critic",
        finding=2,
        verdict="refuted",
        probe="post-merge read-only probe, ran `git show HEAD`: the second finding is false",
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


def test_refutation_pass_preserves_the_original_blob_reference(repo, tmp_path):
    """Settling history inflates findings for comparison, never for a larger duplicate record."""
    wording = _setup(repo, tmp_path)
    cfg = repo / ".ddflow" / "config.toml"
    cfg.write_text(
        cfg.read_text().replace("max_rounds = 0", "max_rounds = 1")
        + "\n[log]\nevidence_blobs = true\n"
    )
    wording.write_text("post-merge finding detail " + "x" * 20_000)
    _full_review(repo)
    original = _state(repo).gates["critic"].evidence
    assert B.is_stub(original["chunk_findings"]), original
    digests = [finding["digest"] for finding in LB.full(original)["chunk_findings"]]

    log = EventLog(repo)
    head = _commit_all(repo)
    log.append("worktree.merged", "T1", {"sha": head, "branch_head": head})
    log.append("item.reworked", "T1", {"sha": head})
    log.append(
        "gate.partial",
        "T1",
        {"gate": "critic", "reason": "hand-recorded coverage gap after the merge"},
    )
    for n, digest in enumerate(digests, 1):
        out = api.triage(
            repo,
            "T1",
            gate="critic",
            finding=n,
            verdict="refuted",
            probe=f"read-only probe {n}: {digest} does not identify a defect",
        )
        assert out.exit == OK, out.reason

    settled = _state(repo).gates["critic"]
    assert settled.outcome == "passed", settled.reason
    assert B.is_stub(settled.evidence["chunk_findings"]), settled.evidence
    assert settled.evidence["chunk_findings"] == original["chunk_findings"]
    assert settled.evidence["reviewed_head"] == original["reviewed_head"]
