"""B0a88bf1afd: the spent-gate hint promised that re-stating one verdict settles the gate. That
holds only while every file changed since that round is one a confirmed finding cites: a change
elsewhere outside the exempt globs (AA-lane-native-auth changed other modules along with its fixes) makes the
triage refuse, so the hint must say so and name the routes that do settle it.

The falsifier: AA-lane-native-auth fixed its last round's findings, re-stated #1 on both spent
gates as the hint said, and both stayed failed ('ask the operator for one more round')."""

from __future__ import annotations

from ddflow.services.review_retriage import settled_by_retriage

SPENT = {"findings": 3, "refuted": 1, "confirmed": 2, "untriaged": 0}


def _hint(counts=SPENT):
    return settled_by_retriage("X-1", "critic", "failed", counts, 4, 4)


def test_the_hint_says_a_re_stated_verdict_settles_only_the_reviewed_files():
    h = _hint()
    assert "ddflow review triage X-1 --gate critic --finding" in h
    assert "every file changed since that round is one a confirmed finding cites" in h
    assert "a confirmed verdict means the finding is fixed" in h
    # tests and reviewed docs are exempt by the review config: never named as blocking
    assert "triage_ignore_globs or doc_globs exempts (tests, reviewed docs)" in h
    assert "(a test," not in h


def test_after_a_fix_the_hint_names_the_routes_that_settle_the_gate():
    h = _hint()
    assert "--approval request" in h  # one operator-approved round re-checks the fix
    assert "filed as <id>" in h  # or each confirmed finding is filed
    assert "ddflow gate skip X-1 critic" in h  # or the operator waives the gate


def test_no_hint_while_rounds_remain_or_findings_lack_a_verdict():
    assert settled_by_retriage("X-1", "critic", "failed", SPENT, 2, 4) == ""
    assert _hint({"findings": 1, "refuted": 0, "confirmed": 0, "untriaged": 1}) == ""
    assert settled_by_retriage("X-1", "critic", "passed", SPENT, 4, 4) == ""
