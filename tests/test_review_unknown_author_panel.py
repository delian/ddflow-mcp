"""A cross-family panel counts only reviewers with a known family and an approved entry
(B28cca10042).

B1a30dc3303 lets an unknown author be judged independent when reviewers of TWO OR MORE families
reviewed. The panel's families were taken from `reviewer_families`, which kept the literal
'unknown' (a preset that declares `family = "unknown"`) as a second family, and approval was
checked only for the identifying reviewer, so an unapproved tool-written reviewer listed second
contributed its family. Either way one known family plus an unidentified or unapproved reviewer
read as tier `family`. Now 'unknown' never counts, and each panel member recorded in
`reviewer_panel` is checked for approval like the identifying reviewer.
"""

from __future__ import annotations

import pytest
from test_gates import item

from ddflow.api.review.records import _reviewer_families_of, _reviewer_panel_of
from ddflow.core.model import fold
from ddflow.services import gates as G
from ddflow.services.gates import reviewers as GR
from ddflow.services.review import model as RV


@pytest.fixture
def gd(repo, cfg):
    return G.load_gates(repo, cfg)


def _passed(log, cfg, gd, evidence, gate="critic"):
    G.record(log, cfg, "T1", gate, "passed", evidence=evidence, gates=gd)


def test_an_unknown_family_is_not_a_second_family(log, cfg, gd):
    item(log)
    _passed(log, cfg, gd, {"reviewer": "grok", "model": "grok-4.7", "family": "xai",
                           "reviewer_families": ["unknown", "xai"]})  # fmt: skip
    tier, why = GR.independence_tier(fold(log.read_all()), cfg, "T1", "")
    assert tier == "none", why


def test_an_unapproved_panel_member_contributes_no_family(log, cfg, gd):
    item(log)
    log.append("reviewer.configured", "tool-r", {"digest": "d-tool", "kind": "openai"})
    _passed(
        log, cfg, gd,
        {"reviewer": "grok", "model": "grok-4.7", "family": "xai",
         "reviewer_families": ["google", "xai"],
         "reviewer_panel": [
             {"reviewer": "grok", "family": "xai", "reviewer_digest": ""},
             {"reviewer": "tool-r", "family": "google", "reviewer_digest": "d-tool"},
         ]},
    )  # fmt: skip
    tier, why = GR.independence_tier(fold(log.read_all()), cfg, "T1", "")
    assert tier == "none", why


def test_an_approved_panel_member_still_counts(log, cfg, gd):
    item(log)
    log.append("reviewer.configured", "tool-r", {"digest": "d-tool", "kind": "openai"})
    log.append("reviewer.approved", "tool-r", {"digest": "d-tool", "user": "op"})
    _passed(
        log, cfg, gd,
        {"reviewer": "grok", "model": "grok-4.7", "family": "xai",
         "reviewer_families": ["google", "xai"],
         "reviewer_panel": [
             {"reviewer": "grok", "family": "xai", "reviewer_digest": ""},
             {"reviewer": "tool-r", "family": "google", "reviewer_digest": "d-tool"},
         ]},
    )  # fmt: skip
    tier, why = GR.independence_tier(fold(log.read_all()), cfg, "T1", "")
    assert tier == "family", why


def _result(reviewer, family, status=None):
    r = RV.ReviewResult.__new__(RV.ReviewResult)
    r.reviewer, r.family, r.status = reviewer, family, status or RV.REVIEWED
    return r


def test_the_recorded_families_drop_unknown_and_the_panel_names_each_member():
    results = [_result("grok", "xai"), _result("cli", "unknown"), _result("g", "Google")]
    assert _reviewer_families_of(results) == ["google", "xai"]
    panel = _reviewer_panel_of(results, lambda name: {"g": "d-g"}.get(name, ""))
    assert panel == [
        {"reviewer": "g", "family": "google", "reviewer_digest": "d-g"},
        {"reviewer": "grok", "family": "xai", "reviewer_digest": ""},
    ]


def test_an_older_record_without_a_panel_still_counts_its_families(log, cfg, gd):
    """The legacy path: a record written before `reviewer_panel` keeps B1a30dc3303's rule."""
    item(log)
    _passed(log, cfg, gd, {"reviewer": "grok", "model": "grok-4.7", "family": "xai",
                           "reviewer_families": ["google", "xai"]})  # fmt: skip
    tier, why = GR.independence_tier(fold(log.read_all()), cfg, "T1", "")
    assert tier == "family", why


def test_a_null_panel_family_is_no_family(log, cfg, gd):
    item(log)
    _passed(
        log, cfg, gd,
        {"reviewer": "grok", "model": "grok-4.7", "family": "xai",
         "reviewer_panel": [{"reviewer": "x", "family": None, "reviewer_digest": ""},
                            {"reviewer": "grok", "family": "xai", "reviewer_digest": ""}]},
    )  # fmt: skip
    assert GR.independence_tier(fold(log.read_all()), cfg, "T1", "")[0] == "none"


def test_the_review_record_is_written_with_the_panel_evidence(tmp_path, monkeypatch):
    """The writer: `_record_review` builds its evidence through `_panel_evidence`, which
    names each member with the digest of its entry."""
    import inspect

    from ddflow.api.review import gate as RG
    from ddflow.api.review import records as RR
    from ddflow.services import reviewer_trust as RT

    assert "_panel_evidence(results" in inspect.getsource(RG._record_review)
    monkeypatch.setattr(RT, "digest_of", lambda _root, name: f"d-{name}")
    got = RR._panel_evidence([_result("grok", "xai"), _result("cli", "unknown")], tmp_path)
    assert got == {
        "reviewer_families": ["xai"],
        "reviewer_panel": [{"reviewer": "grok", "family": "xai", "reviewer_digest": "d-grok"}],
    }
