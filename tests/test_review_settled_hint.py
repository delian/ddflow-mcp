"""B8243ea43e2: a failed review gate whose findings ALL carry a verdict and whose round
budget is spent says how it settles: a re-triage of one finding, not another forced round.

A round past the cap (a forced one) that re-raises findings already triaged by digest leaves
the gate `failed` with 0 untriaged. Nothing in the review output or the merge/complete blocker
named the re-triage that settles it from the recorded verdicts (`_settle_after_cap`), only a
`--force` round, which costs an operator approval for no new information.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_review_round_budget import _gate, _git, _setup

import ddflow.api.review as api
import ddflow.services.identity as ID
from ddflow.config import Config
from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.services import gates as GD


def _spent_gate_with_every_finding_triaged(repo, tmp_path, monkeypatch):
    """Round 1 triaged (1 confirmed, 2 refuted), round 2 and a forced round re-raise the same."""
    for var in (*ID.HARNESS_MARKERS, "DDFLOW_AGENT"):
        monkeypatch.delenv(var, raising=False)  # a person's `--force --reason` lifts the cap
    wt = _setup(repo, tmp_path, findings=2)
    assert api.review(repo, gate="critic", item="T1").data["outcome"] == "failed"
    for n, verdict in ((1, "confirmed"), (2, "refuted")):
        out = api.triage(
            repo,
            "T1",
            gate="critic",
            finding=n,
            verdict=verdict,
            probe="`pytest -k probe`: ran it, ok",
        )
        assert out.exit == 0, out.reason
    (wt / "f1.py").write_text("x = 2  # fixed\n")
    _git(wt, "add", "-A")
    _git(wt, "commit", "-qm", "fix")
    assert api.review(repo, gate="critic", item="T1").data["outcome"] == "failed"
    forced = api.review(repo, gate="critic", item="T1", force=True, reason="operator asked")
    assert forced.exit == 0 and forced.data["outcome"] == "failed"
    return forced


def test_the_review_says_a_retriage_settles_a_spent_gate_whose_findings_all_have_verdicts(
    repo, tmp_path, monkeypatch
):
    forced = _spent_gate_with_every_finding_triaged(repo, tmp_path, monkeypatch)
    text = forced.data["text"]
    assert "every finding" in text and "already has a verdict" in text, text
    assert "ddflow review triage T1 --gate critic --finding" in text, text


def test_the_merge_blocker_names_the_retriage_not_only_a_forced_round(repo, tmp_path, monkeypatch):
    _spent_gate_with_every_finding_triaged(repo, tmp_path, monkeypatch)
    st = fold(EventLog(repo).read_all(), strict=False)
    blockers = GD.failed_review_blockers(st, Config.load(repo), "T1", None)
    assert blockers, "the gate is failed with a confirmed finding no delta cleared"
    assert "already has a verdict" in blockers[0], blockers[0]
    assert "ddflow review triage T1 --gate critic --finding" in blockers[0], blockers[0]


def test_the_hint_is_the_truth_the_retriage_does_settle_the_gate(repo, tmp_path, monkeypatch):
    _spent_gate_with_every_finding_triaged(repo, tmp_path, monkeypatch)
    assert _gate(repo).outcome == "failed"
    out = api.triage(
        repo,
        "T1",
        gate="critic",
        finding=1,
        verdict="confirmed",
        probe="`pytest -k probe`: fixed",
        replace=True,
    )
    assert out.exit == 0 and _gate(repo).outcome == "passed", out.data.get("text")


def test_no_hint_while_a_finding_has_no_verdict(repo, tmp_path, monkeypatch):
    for var in (*ID.HARNESS_MARKERS, "DDFLOW_AGENT"):
        monkeypatch.delenv(var, raising=False)
    _setup(repo, tmp_path, findings=2)
    out = api.review(repo, gate="critic", item="T1")
    assert out.data["outcome"] == "failed"
    assert "already has a verdict" not in out.data["text"]
