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
from conftest import run_cli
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


def _two_reviewers(repo, tmp_path, second_family: str, model: str = "gemini-2.5-pro") -> None:
    """An unknown author (no session model, no family); critic goes to grok (xai) and a second
    reviewer of ``second_family``; both review clean. Real `ddflow review`, command reviewers."""
    from test_review_identifying_reviewer import _git, _reviewer

    xai = _reviewer(tmp_path / "rxai")
    other = _reviewer(tmp_path / "rother")
    run_cli(repo, "init")
    (repo / ".ddflow" / "config.toml").write_text(
        "[worktree]\nenabled = false\n"
        f'[[reviewer]]\nname = "grok"\nkind = "command"\ncommand = "{xai}"\n'
        'model = "grok-4.7"\nfamily = "xai"\ngates = ["critic"]\n'
        f'[[reviewer]]\nname = "other"\nkind = "command"\ncommand = "{other}"\n'
        f'model = "{model}"\nfamily = "{second_family}"\ngates = ["critic"]\n'
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "ddflow")
    run_cli(repo, "task", "add", "T1", "--title", "add files", "--globs", "*.py")
    _git(repo, "checkout", "-q", "-b", "feat")
    (repo / "x.py").write_text("x = 1\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "work")


def _independent(repo) -> tuple[bool, str]:
    from ddflow.config import Config
    from ddflow.infra.log import EventLog

    st = fold(EventLog(repo).read_all(), strict=False)
    return G.reviewer_independence(st, Config.load(repo, env={}), "T1", "")


def test_a_real_review_with_an_unknown_family_member_is_not_independent(repo, tmp_path):
    import ddflow.api.review as api

    _two_reviewers(repo, tmp_path, "unknown", model="mystery-model-9")
    assert api.review(repo, gate="critic", item="T1", branch="feat").exit == 0
    ok, why = _independent(repo)
    assert not ok, why


def test_a_real_review_records_the_panel_and_an_unapproved_member_does_not_count(repo, tmp_path):
    import ddflow.api.review as api
    from ddflow.infra.log import EventLog
    from ddflow.services import reviewer_trust as RT

    _two_reviewers(repo, tmp_path, "google")
    # the second entry was written by a tool and no person approved it
    EventLog(repo, "tool").append(
        "reviewer.configured", "other", {"digest": RT.digest_of(repo, "other"), "kind": "command"}
    )
    assert api.review(repo, gate="critic", item="T1", branch="feat").exit == 0
    ev = fold(EventLog(repo).read_all(), strict=False).items["T1"].gates["critic"].evidence
    assert {m["reviewer"] for m in ev["reviewer_panel"]} == {"grok", "other"}, ev
    ok, why = _independent(repo)
    assert not ok, why


def test_b2110668745_triage_carry_preserves_both_panel_fields(log, cfg, gd):
    """An unknown author keeps the verified two-family panel after a hand-recorded triage pass."""
    item(log)
    _passed(
        log,
        cfg,
        gd,
        {
            "reviewer": "grok",
            "model": "grok-4.7",
            "family": "xai",
            "review_kind": "full",
            "reviewer_families": ["google", "xai"],
            "reviewer_panel": [
                {"reviewer": "gemini", "family": "google", "reviewer_digest": ""},
                {"reviewer": "grok", "family": "xai", "reviewer_digest": ""},
            ],
        },
    )
    _passed(log, cfg, gd, {"note": "triaged"})

    st = fold(log.read_all())
    evidence = st.items["T1"].gates["critic"].evidence
    assert evidence["reviewer_families"] == ["google", "xai"]
    assert {m["family"] for m in evidence["reviewer_panel"]} == {"google", "xai"}
    assert GR.independence_tier(st, cfg, "T1", "")[0] == "family"


def test_b2110668745_unidentified_identifying_reviewer_keeps_legacy_panel(log, cfg, gd):
    """Identify-output fallback loses no verified legacy panel families."""
    item(log)
    _passed(
        log,
        cfg,
        gd,
        {
            "reviewer": "mystery-reviewer",
            "model": "mystery-model-9",
            "family": "unknown",
            "reviewer_families": ["google", "xai"],
        },
    )

    st = fold(log.read_all())
    fams, anonymous, _unapproved = GR._reviewer_fams(st, st.items["T1"], gd, cfg)
    assert anonymous == ["critic=mystery-model-9"]
    assert {family for _gate, family in fams} == {"google", "xai"}
    assert GR.independence_tier(st, cfg, "T1", "")[0] == "family"


def test_b2110668745_unidentified_identifying_reviewer_keeps_verified_panel(log, cfg, gd):
    """An unknown identifying family cannot hide actual different-family panel entries."""
    item(log)
    _passed(
        log,
        cfg,
        gd,
        {
            "reviewer": "mystery-reviewer",
            "model": "mystery-model-9",
            "family": "unknown",
            "reviewer_panel": [
                {"reviewer": "mystery-reviewer", "family": "unknown", "reviewer_digest": ""},
                {"reviewer": "gemini", "family": "google", "reviewer_digest": ""},
                {"reviewer": "grok", "family": "xai", "reviewer_digest": ""},
            ],
        },
    )

    st = fold(log.read_all())
    assert GR.independence_tier(st, cfg, "T1", "")[0] == "family"
