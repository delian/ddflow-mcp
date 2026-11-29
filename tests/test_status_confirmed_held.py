"""`gate status` names the earlier confirmed findings `complete` still blocks on (B4e861b3f09).

A later FULL round that raises only a new finding (triaged refuted) made the triage line read
'1 finding(s): 1 refuted, 0 confirmed' while `complete --check` refused on the earlier confirmed
finding that no delta round had cleared. The status view must say what holds the gate.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli
from test_complete_failed_review_gate import _commit, _complete, _failed_and_confirmed, _setup

import ddflow.api.review as api

BLOCKER = "have no later delta round"


def _confirmed_then_a_clean_full_round(repo: Path) -> None:
    out = api.review(repo, gate="critic", item="T1", branch="feat")
    assert out.data["outcome"] == "failed", out.data
    t = api.triage(repo, "T1", gate="critic", finding=1, verdict="confirmed", probe="fixed in x.py")
    assert t.exit == 0, t.reason
    # fix x.py, add a change that draws a NEW finding, and review in FULL (not a delta)
    _commit(repo, "x.py", "x = 1\n")
    _commit(repo, "z.py", "z = 1  # FINDME-H\n")
    out = api.review(repo, gate="critic", item="T1", branch="feat", full=True)
    assert out.data["outcome"] == "failed", out.data
    t = api.triage(
        repo,
        "T1",
        gate="critic",
        finding=1,
        verdict="refuted",
        probe="`pytest -k probe` ran it: fine",
    )
    assert t.exit == 0, t.reason


def test_gate_status_names_the_earlier_confirmed_finding_complete_holds(repo, tmp_path):
    _setup(repo, tmp_path)
    _confirmed_then_a_clean_full_round(repo)
    _code, text = _complete(repo, "--check")
    assert BLOCKER not in text, text
    _code, out, _err = run_cli(repo, "gate", "status", "T1")
    line = next(ln for ln in out.splitlines() if "] critic" in ln)
    assert "x.py:1" not in line, line


def test_a_clean_full_round_clears_a_confirmed_finding_for_merge(repo, tmp_path):
    _setup(repo, tmp_path)
    _failed_and_confirmed(repo)
    _commit(repo, "x.py", "x = 1\n")
    out = api.review(repo, gate="critic", item="T1", branch="feat", full=True)
    assert out.data["outcome"] == "passed", out.data
    _code, text = _complete(repo, "--check")
    assert "have no later delta round" not in text, text
    _code, out, _err = run_cli(repo, "gate", "status", "T1")
    line = next(ln for ln in out.splitlines() if "] critic" in ln)
    assert "x.py:1" not in line or "complete" not in line, line


def test_no_hold_note_once_a_delta_round_clears_it(repo, tmp_path):
    _setup(repo, tmp_path)
    _confirmed_then_a_clean_full_round(repo)
    _commit(repo, "w.py", "w = 1\n")
    api.review(repo, gate="critic", item="T1", branch="feat", delta=True)
    _code, text = _complete(repo, "--check")
    assert BLOCKER not in text, text
    _code, out, _err = run_cli(repo, "gate", "status", "T1")
    line = next(ln for ln in out.splitlines() if "] critic" in ln)
    assert "x.py:1" not in line, line


def test_a_delta_round_that_raises_it_again_is_not_called_absent(repo, tmp_path):
    """The note says no later delta round CLEARED the finding: a delta that re-raised it ran."""
    _setup(repo, tmp_path)
    out = api.review(repo, gate="critic", item="T1", branch="feat")
    assert out.data["outcome"] == "failed", out.data
    t = api.triage(repo, "T1", gate="critic", finding=1, verdict="confirmed", probe="fixed in x.py")
    assert t.exit == 0, t.reason
    _commit(repo, "w.py", "w = 1  # FINDME\n")  # the delta raises the x.py-style finding again
    api.review(repo, gate="critic", item="T1", branch="feat", delta=True)
    _code, out, _err = run_cli(repo, "gate", "status", "T1")
    line = next(ln for ln in out.splitlines() if "] critic" in ln)
    assert "1 delta round" in line, line
    assert "no later delta round cleared" in line, line


def test_unreadable_findings_get_a_note_not_silence(repo, tmp_path, monkeypatch):
    """roborev 5239: findings that cannot be read back block complete, so status says so."""
    from ddflow.core import blobref as B
    from ddflow.core.model import fold
    from ddflow.infra.log import EventLog
    from ddflow.services.gates import failed_review as FR

    _setup(repo, tmp_path)
    _confirmed_then_a_clean_full_round(repo)
    it = fold(EventLog(repo).read_all(), strict=False).items["T1"]
    monkeypatch.setattr(
        FR.LB, "full", lambda ev: {"chunk_findings": B.Unavailable("abc", "is missing")}
    )
    notes = FR._held_confirmed(it, [("critic", "failed")], set(), lambda f: True)
    assert "cannot be read back" in notes.get("critic", ""), notes


def test_a_gate_without_a_reviewer_now_gets_no_hold_note(repo, tmp_path):
    """roborev 5241: complete asks only gates whose current definition has a reviewer."""
    from ddflow.core.model import fold
    from ddflow.infra.log import EventLog
    from ddflow.services.gates import failed_review as FR
    from ddflow.services.gates.defs import GateDef
    from ddflow.services.gates.outcomes import is_triageable

    _setup(repo, tmp_path)
    _confirmed_then_a_clean_full_round(repo)
    it = fold(EventLog(repo).read_all(), strict=False).items["T1"]
    rows = [("critic", "failed")]
    assert "critic" not in FR._held_confirmed(it, rows, set(), is_triageable)
    defs = {"critic": GateDef(id="critic", command="true")}  # reconfigured as a command gate
    assert FR._held_confirmed(it, rows, set(), is_triageable, defs) == {}


def test_unreadable_findings_are_noted_even_with_no_triage(repo, tmp_path, monkeypatch):
    """roborev 5246: an untriaged review whose findings blob is lost still blocks complete."""
    from ddflow.core import blobref as B
    from ddflow.core.model import fold
    from ddflow.infra.log import EventLog
    from ddflow.services.gates import failed_review as FR
    from ddflow.services.gates.outcomes import is_triageable

    _setup(repo, tmp_path)
    api.review(repo, gate="critic", item="T1", branch="feat")  # a finding, never triaged
    it = fold(EventLog(repo).read_all(), strict=False).items["T1"]
    assert not it.triage.get("critic")
    monkeypatch.setattr(
        FR.LB, "full", lambda ev: {"chunk_findings": B.Unavailable("abc", "is missing")}
    )
    notes = FR._held_confirmed(it, [("critic", "passed")], set(), is_triageable)
    assert "cannot be read back" in notes.get("critic", ""), notes
