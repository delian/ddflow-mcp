"""A CONFIRMED review finding blocks completion until it is fixed, filed or waived (B5280e03da1).

Operator 2026-11-24 ('Yes, unfixed confirmed findings block', D-completion-and-first-run-answers-
2026-11-24, amending D-review-triage). Fixed: a later complete delta round did not raise it again.
Filed: the confirmed triage's probe names a bug or task that exists. Waived: the operator's
`gate skip --reason`. A refuted finding never blocks. The block follows the finding, not the
gate's outcome: a review gate that reads PASSED over a confirmed, unresolved finding (a panel's
other reviewer came back clean; the gate was recorded by hand) still holds `complete` back.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli
from test_complete_failed_review_gate import _commit, _complete, _setup

import ddflow.api.review as api
from ddflow.core.model import fold
from ddflow.infra.log import EventLog

BLOCKER = "confirmed review finding(s) not fixed, filed or waived"


def _confirmed(repo: Path, probe: str = "fixed in x.py") -> None:
    out = api.review(repo, gate="critic", item="T1", branch="feat")
    assert out.data["outcome"] == "failed", out.data
    t = api.triage(repo, "T1", gate="critic", finding=1, verdict="confirmed", probe=probe)
    assert t.exit == 0, t.reason


def _passed_over_it(repo: Path) -> None:
    """The gate reads PASSED while the confirmed finding stands (a clean round of another
    reviewer, or a hand record): appended as the event the fold reads."""
    log = EventLog(repo)
    log.append("gate.passed", "T1", {"gate": "critic", "evidence": {"note": "clean panel round"}})


def test_a_passed_gate_over_a_confirmed_unresolved_finding_blocks_complete(repo, tmp_path):
    _setup(repo, tmp_path)
    _confirmed(repo)
    _passed_over_it(repo)
    it = fold(EventLog(repo).read_all(), strict=False).items["T1"]
    assert it.gate_outcome("critic") == "passed", it.gates["critic"]
    code, text = _complete(repo)
    assert code == 3 and BLOCKER in text and "critic" in text, text
    code, text = _complete(repo, "--force")
    assert code == 3 and BLOCKER in text, text


def test_a_confirmed_finding_filed_as_a_bug_stops_blocking(repo, tmp_path):
    _setup(repo, tmp_path)
    code, out, err = run_cli(
        repo, "bug", "found", "--new", "--summary", "x.py is wrong", "--item", "T1", "--no-task"
    )
    assert code == 0, out + err
    bug = next(iter(fold(EventLog(repo).read_all(), strict=False).bugs))
    _confirmed(repo, probe=f"filed as {bug}")
    _passed_over_it(repo)
    assert BLOCKER not in _complete(repo)[1]


def test_a_probe_naming_nothing_that_exists_is_not_a_filing(repo, tmp_path):
    _setup(repo, tmp_path)
    _confirmed(repo, probe="`pytest -k probe`: filed as B0000000000")
    _passed_over_it(repo)
    assert BLOCKER in _complete(repo)[1]


def test_a_fixed_finding_stops_blocking(repo, tmp_path):
    _setup(repo, tmp_path)
    _confirmed(repo)
    _commit(repo, "x.py", "x = 1\n")
    api.review(repo, gate="critic", item="T1", branch="feat")  # the delta does not raise it
    _passed_over_it(repo)
    assert BLOCKER not in _complete(repo)[1]


def test_a_refuted_finding_never_blocks(repo, tmp_path):
    _setup(repo, tmp_path)
    api.review(repo, gate="critic", item="T1", branch="feat")
    t = api.triage(
        repo,
        "T1",
        gate="critic",
        finding=1,
        verdict="refuted",
        probe="`pytest -k probe` ran it: fine",
    )
    assert t.exit == 0, t.reason
    _passed_over_it(repo)
    assert BLOCKER not in _complete(repo)[1]


def test_filed_is_read_from_a_probe_by_whole_id_tokens():
    """A short id (`T1`) and an id closing a sentence (`filed as B123.`) are filings; a prefix of
    a known id, or an id nobody has, is not."""
    from ddflow.services.gates.failed_review import _filed

    known = {"T1", "B123456789a", "fix-x.y"}
    assert _filed("filed as T1", known) and _filed("filed as B123456789a.", known)
    assert _filed("tracked in (fix-x.y), see it", known) and _filed("T1: fixed later", known)
    assert not _filed("filed as B1234", known) and not _filed("filed as T10", known)
    assert not _filed("filed as nothing", known) and not _filed("filed as T1", None)
