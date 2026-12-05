"""Per-gate finding numbers when gates have different findings (bug Bcombinedtriagenumbers).

When `critic` has 3 findings and `rubber_duck` has 2 findings, finding #1 on `rubber_duck`
is not finding #1 on `critic`. Triage must:
- show the gate's own numbered list with digests and a per-gate numbering note on the
  verdict prompt,
- refuse a numbered triage whose probe does not mention the target finding's location,
- allow keying by digest or mentioning the target finding's location.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli

import ddflow.api.review as api
from ddflow.config import Config
from ddflow.infra.log import EventLog
from ddflow.services import gates as GD

OK = 0


def _setup_two_gates(repo: Path) -> None:
    run_cli(repo, "init")
    run_cli(repo, "task", "add", "T1", "--title", "fix bug", "--globs", "*.py")
    log = EventLog(repo)
    cfg = Config.load(repo)
    GD.record(
        log,
        cfg,
        "T1",
        "critic",
        "failed",
        reason="findings",
        evidence={
            "chunk_findings": [
                {
                    "severity": "HIGH",
                    "location": "c1.py:10",
                    "title": "c1 issue",
                    "detail": "c1 detail",
                    "digest": "aaaa1111aaaa1111",
                },
                {
                    "severity": "MEDIUM",
                    "location": "c2.py:20",
                    "title": "c2 issue",
                    "detail": "c2 detail",
                    "digest": "bbbb2222bbbb2222",
                },
                {
                    "severity": "LOW",
                    "location": "c3.py:30",
                    "title": "c3 issue",
                    "detail": "c3 detail",
                    "digest": "cccc3333cccc3333",
                },
            ]
        },
    )
    GD.record(
        log,
        cfg,
        "T1",
        "rubber_duck",
        "failed",
        reason="findings",
        evidence={
            "chunk_findings": [
                {
                    "severity": "HIGH",
                    "location": "d1.py:5",
                    "title": "d1 issue",
                    "detail": "d1 detail",
                    "digest": "dddd4444dddd4444",
                },
                {
                    "severity": "MEDIUM",
                    "location": "pkg/d2.py:12",
                    "title": "d2 issue",
                    "detail": "d2 detail",
                    "digest": "eeee5555eeee5555",
                },
            ]
        },
    )


def _triaged(repo: Path) -> list:
    return [e for e in EventLog(repo).read_all() if e.kind == "review.triaged"]


def test_verdict_prompt_prints_gate_list_with_digests_and_per_gate_note(repo):
    _setup_two_gates(repo)
    out = api.triage(repo, "T1", gate="rubber_duck")
    assert out.exit != OK
    msg = out.reason + out.data.get("text", "")
    assert "rubber_duck #1" in msg and "d1.py:5" in msg
    assert "dddd4444dddd4444" in msg
    assert "rubber_duck #2" in msg and "pkg/d2.py:12" in msg
    assert "eeee5555eeee5555" in msg
    assert "per gate" in msg.lower()


def test_numbered_triage_refuses_probe_missing_location_when_gates_differ(repo):
    _setup_two_gates(repo)
    out_refuted = api.triage(
        repo,
        "T1",
        gate="rubber_duck",
        finding=1,
        verdict="refuted",
        probe="`pytest -k probe`: c1.py:10 is safe",
    )
    assert out_refuted.exit != OK, out_refuted
    why = out_refuted.reason + out_refuted.data.get("text", "")
    assert "d1.py:5" in why and "dddd4444dddd4444" in why

    out_confirmed = api.triage(
        repo,
        "T1",
        gate="rubber_duck",
        finding=2,
        verdict="confirmed",
        probe="fixed c3.py:30 in abc1234",
    )
    assert out_confirmed.exit != OK, out_confirmed
    assert _triaged(repo) == []


def test_probe_with_substring_filename_does_not_satisfy_location(repo):
    run_cli(repo, "init")
    run_cli(repo, "task", "add", "T1", "--title", "t", "--globs", "*.py")
    log = EventLog(repo)
    cfg = Config.load(repo)
    GD.record(
        log,
        cfg,
        "T1",
        "critic",
        "failed",
        reason="findings",
        evidence={
            "chunk_findings": [
                {
                    "severity": "HIGH",
                    "location": "other.py:1",
                    "title": "o",
                    "detail": "o",
                    "digest": "1111aaaa1111aaaa",
                },
                {
                    "severity": "HIGH",
                    "location": "more.py:2",
                    "title": "m",
                    "detail": "m",
                    "digest": "2222bbbb2222bbbb",
                },
            ]
        },
    )
    GD.record(
        log,
        cfg,
        "T1",
        "rubber_duck",
        "failed",
        reason="findings",
        evidence={
            "chunk_findings": [
                {
                    "severity": "HIGH",
                    "location": "a.py:1",
                    "title": "a",
                    "detail": "a",
                    "digest": "3333cccc3333cccc",
                },
            ]
        },
    )
    out = api.triage(
        repo,
        "T1",
        gate="rubber_duck",
        finding=1,
        verdict="refuted",
        probe="`pytest -k probe`: extra.py:1 is safe",
    )
    assert out.exit != OK, out
    assert _triaged(repo) == []


def test_numbered_triage_accepts_probe_mentioning_location_or_basename(repo):
    _setup_two_gates(repo)
    out1 = api.triage(
        repo,
        "T1",
        gate="rubber_duck",
        finding=1,
        verdict="refuted",
        probe="`pytest -k probe`: d1.py:5 is intended",
    )
    assert out1.exit == OK, out1.reason
    out2 = api.triage(
        repo,
        "T1",
        gate="rubber_duck",
        finding=2,
        verdict="confirmed",
        probe="fixed d2.py in abc1234",
    )
    assert out2.exit == OK, out2.reason
    assert [e.data["digest"] for e in _triaged(repo)] == [
        "dddd4444dddd4444",
        "eeee5555eeee5555",
    ]


def test_digest_triage_succeeds_without_location_when_gates_differ(repo):
    _setup_two_gates(repo)
    out = api.triage(
        repo,
        "T1",
        gate="rubber_duck",
        finding="eeee5555",
        verdict="refuted",
        probe="`pytest -k probe`: checked, harmless",
    )
    assert out.exit == OK, out.reason
    assert [e.data["digest"] for e in _triaged(repo)] == ["eeee5555eeee5555"]


@pytest.mark.parametrize("reference", ["aaaa1111aaaa1111", "aaaa1111"], ids=["exact", "prefix"])
def test_digest_triage_accepts_repeated_rows_for_one_digest(repo, reference):
    _setup_two_gates(repo)
    repeated = {
        "severity": "MEDIUM",
        "location": "c1.py:10",
        "title": "repeated finding",
        "detail": "repeated detail",
        "digest": "aaaa1111aaaa1111",
    }
    other = {**repeated, "title": "different finding", "digest": "aaaa1122bbbb2222"}
    GD.record(
        EventLog(repo),
        Config.load(repo),
        "T1",
        "critic",
        "failed",
        reason="findings",
        evidence={"chunk_findings": [repeated, repeated, other]},
    )
    triage = {
        "gate": "critic",
        "verdict": "refuted",
        "probe": "`pytest -k repeated_rows`: checked the duplicate digest fixture",
    }

    ambiguous = api.triage(repo, "T1", finding="aaaa11", **triage)
    assert ambiguous.exit != OK and "matches 3 findings" in ambiguous.reason
    assert not _triaged(repo)

    out = api.triage(repo, "T1", finding=reference, **triage)
    assert out.exit == OK, out.reason
    assert [e.data["digest"] for e in _triaged(repo)] == [repeated["digest"]]


def test_prose_period_and_relative_dot_slash_location_are_accepted(repo):
    _setup_two_gates(repo)
    out1 = api.triage(
        repo,
        "T1",
        gate="rubber_duck",
        finding=1,
        verdict="refuted",
        probe="`pytest -k probe`: checked, harmless; see d1.py.",
    )
    assert out1.exit == OK, out1.reason
    out2 = api.triage(
        repo,
        "T1",
        gate="rubber_duck",
        finding=2,
        verdict="confirmed",
        probe="fixed in ./pkg/d2.py.",
    )
    assert out2.exit == OK, out2.reason
    out3 = api.triage(
        repo,
        "T1",
        gate="rubber_duck",
        finding=2,
        verdict="confirmed",
        probe="fixed /pkg/d2.py in abc1234",
        replace=True,
    )
    assert out3.exit == OK, out3.reason


def test_reordered_findings_at_same_location_still_require_location(repo):
    run_cli(repo, "init")
    run_cli(repo, "task", "add", "T1", "--title", "t", "--globs", "*.py")
    log = EventLog(repo)
    cfg = Config.load(repo)
    fa = {
        "severity": "HIGH",
        "location": "x.py:1",
        "title": "A",
        "detail": "A",
        "digest": "aaaa1111aaaa1111",
    }
    fb = {
        "severity": "HIGH",
        "location": "x.py:1",
        "title": "B",
        "detail": "B",
        "digest": "bbbb2222bbbb2222",
    }
    GD.record(
        log, cfg, "T1", "critic", "failed", reason="findings", evidence={"chunk_findings": [fa, fb]}
    )
    GD.record(
        log,
        cfg,
        "T1",
        "rubber_duck",
        "failed",
        reason="findings",
        evidence={"chunk_findings": [fb, fa]},
    )
    out = api.triage(
        repo,
        "T1",
        gate="rubber_duck",
        finding=1,
        verdict="refuted",
        probe="`pytest -k probe`: checked, harmless",
    )
    assert out.exit != OK, out
    assert _triaged(repo) == []


def test_different_directory_prefix_does_not_match_location(repo):
    _setup_two_gates(repo)
    for bad_probe in (
        "`pytest -k probe`: checked, harmless; see sub/d1.py",
        "`pytest -k probe`: checked, harmless; see sub\\d1.py",
        "`pytest -k probe`: checked, harmless; see (sub)/d1.py",
        "`pytest -k probe`: checked, harmless; see (sub)./d1.py",
    ):
        out = api.triage(
            repo,
            "T1",
            gate="rubber_duck",
            finding=1,
            verdict="refuted",
            probe=bad_probe,
        )
        assert out.exit != OK, bad_probe
    assert _triaged(repo) == []


def test_other_delimiters_before_location_are_accepted(repo):
    _setup_two_gates(repo)
    for good_probe in (
        "`pytest -k probe`: checked, harmless; see <d1.py>",
        "`pytest -k probe`: checked, harmless; see path=d1.py",
        "`pytest -k probe`: checked, harmless; see **d1.py**",
        "`pytest -k probe`: checked, harmless; see (**d1.py**)",
        "`pytest -k probe`: checked, harmless!\nd1.py is the file",
        '`pytest -k probe`: checked, harmless; see "**d1.py**"',
        "`pytest -k probe`: checked, harmless; see '*d1.py*'",
    ):
        out = api.triage(
            repo,
            "T1",
            gate="rubber_duck",
            finding=1,
            verdict="refuted",
            probe=good_probe,
            replace=True,
        )
        assert out.exit == OK, (good_probe, out)


@pytest.mark.parametrize(
    "mention", ["Location:**d1.py:12**", "|check|d1.py|"], ids=["label", "table"]
)
def test_numbered_triage_accepts_markup_attached_to_location(repo, mention):
    _setup_two_gates(repo)
    out = api.triage(
        repo,
        "T1",
        gate="rubber_duck",
        finding=1,
        verdict="refuted",
        probe=f"`pytest -k probe`: checked, harmless.\n{mention}",
    )
    assert out.exit == OK, out


def test_joined_punctuation_before_location_is_refused(repo):
    _setup_two_gates(repo)
    for bad_probe in (
        "`pytest -k probe`: checked, harmless; see name@d1.py",
        "`pytest -k probe`: checked, harmless; see a+d1.py",
        "`pytest -k probe`: checked, harmless; see a~d1.py",
        "`pytest -k probe`: checked, harmless; see a%d1.py",
        "`pytest -k probe`: checked, harmless; see a#d1.py",
        "`pytest -k probe`: checked, harmless; see a$d1.py",
        "`pytest -k probe`: checked, harmless; see a*d1.py",
        "`pytest -k probe`: checked, harmless; see a**d1.py",
        "`pytest -k probe`: checked, harmless; see a|d1.py",
        "`pytest -k probe`: checked, harmless; see Location:**d1.py",
        "`pytest -k probe`: checked, harmless.\n| a | name@d1.py |",
        "`pytest -k probe`: checked, harmless; see name@@d1.py",
        "`pytest -k probe`: checked, harmless; see a++d1.py",
        "`pytest -k probe`: checked, harmless; see user.name+d1.py",
        "`pytest -k probe`: checked, harmless; see v1.2~d1.py",
        "`pytest -k probe`: checked, harmless; see foo()@d1.py",
        "`pytest -k probe`: checked, harmless; see x'@d1.py",
        "`pytest -k probe`: checked, harmless; see a,@d1.py",
        "`pytest -k probe`: checked, harmless; see {a}@d1.py",
    ):
        out = api.triage(
            repo,
            "T1",
            gate="rubber_duck",
            finding=1,
            verdict="refuted",
            probe=bad_probe,
        )
        assert out.exit != OK, bad_probe
    assert _triaged(repo) == []
