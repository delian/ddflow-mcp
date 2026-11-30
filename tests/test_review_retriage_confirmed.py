"""B0a88bf1afd: the spent-gate hint promised that re-stating one verdict settles the gate. That
holds only while every file changed since that round is one a confirmed finding cites: a change
elsewhere outside the exempt globs (AA-lane-native-auth changed other modules along with its fixes) makes the
triage refuse, so the hint must say so and name the routes that do settle it.

The falsifier: AA-lane-native-auth fixed its last round's findings, re-stated #1 on both spent
gates as the hint said, and both stayed failed ('ask the operator for one more round')."""

from __future__ import annotations

import sys
from pathlib import Path

from ddflow.services.review_retriage import settled_by_retriage

sys.path.insert(0, str(Path(__file__).resolve().parent))

SPENT = {"findings": 3, "refuted": 1, "confirmed": 2, "untriaged": 0}


def _hint(counts=SPENT):
    return settled_by_retriage("X-1", "critic", "failed", counts, 4, 4)


def test_the_hint_says_a_re_stated_verdict_settles_only_the_reviewed_files():
    h = _hint()
    assert "ddflow review triage X-1 --gate critic --finding" in h
    assert "every file changed since that round is one a confirmed finding cites" in h
    assert "--replace" in h
    assert "a confirmed verdict means the finding is fixed" in h
    # tests and reviewed docs are exempt by the review config: never named as blocking
    assert "triage_ignore_globs or doc_globs exempts (tests, reviewed docs)" in h
    assert "(a test," not in h


def test_after_a_fix_the_hint_names_the_routes_that_settle_the_gate():
    h = _hint()
    assert "--approval request" in h  # one operator-approved round re-checks the fix
    assert "filed as <id>" in h  # or each confirmed finding is filed
    assert "the gate stays failed on its record, but merge and complete stop counting" in h
    assert "ddflow gate skip X-1 critic" in h  # or the operator waives the gate


def test_no_hint_while_rounds_remain_or_findings_lack_a_verdict():
    assert settled_by_retriage("X-1", "critic", "failed", SPENT, 2, 4) == ""
    assert _hint({"findings": 1, "refuted": 0, "confirmed": 0, "untriaged": 1}) == ""
    assert settled_by_retriage("X-1", "critic", "passed", SPENT, 4, 4) == ""


def test_the_filing_route_does_what_the_hint_says(repo, tmp_path):
    """Over a tree moved outside the confirmed finding's file, a re-stated verdict leaves the gate
    failed, and a probe that names an existing item lets merge/complete stop counting it."""
    from test_review_round_budget import _gate, _git, _setup

    import ddflow.api.review as api
    from ddflow.config import Config
    from ddflow.core.model import fold
    from ddflow.infra.log import EventLog
    from ddflow.services import gates as GD

    wt = _setup(repo, tmp_path)
    for _ in (1, 2):
        assert api.review(repo, gate="critic", item="T1").data["outcome"] == "failed"
    (wt / "f1.py").write_text("x = 2  # the fix\n")
    (wt / "g.py").write_text("y = 1  # a file no finding cites\n")
    _git(wt, "add", "-A")
    _git(wt, "commit", "-qm", "fix plus unrelated change")
    api.triage(
        repo, "T1", gate="critic", finding=1, verdict="confirmed", probe="fixed, test passes"
    )
    assert _gate(repo).outcome == "failed"  # a re-stated verdict does not settle this
    st = fold(EventLog(repo).read_all(), strict=False)
    assert GD.failed_review_blockers(st, Config.load(repo), "T1", None)
    api.triage(
        repo, "T1", gate="critic", finding=1, verdict="confirmed", probe="filed as T1", replace=True
    )
    st = fold(EventLog(repo).read_all(), strict=False)
    assert _gate(repo).outcome == "failed"
    assert not GD.failed_review_blockers(st, Config.load(repo), "T1", None)
