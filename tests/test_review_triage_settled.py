"""`review triage` does not let a bare probe flip a refuted finding to confirmed (B9ce0128a19).

RS-restart-finding: `review triage <item> --gate critic --finding N --confirmed --probe x` was
accepted for findings already settled as refuted, and rewrote them as confirmed (4 refuted / 4
confirmed became 0 / 8) -- the first verdict and its probe silently replaced, on a probe that
names no test and no command. A re-triage with evidence stays allowed (the log keeps both
events) but says what it replaced; flipping a refuted finding to confirmed needs a probe that
can be checked.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli
from test_review_triage_gate import _in_repo, _setup, _triaged  # noqa: F401

import ddflow.api.review as api

FAIL = 1
FIRST = "ran pytest tests/test_a.py -k one: it passes"


def _triage(repo, verdict, probe, gate="critic", **extra):
    return api.triage(repo, "T1", gate=gate, finding=1, verdict=verdict, probe=probe, **extra)


@pytest.mark.parametrize("probe", ["x", "done", "fixed it"])
def test_a_bare_probe_does_not_flip_a_refuted_finding_to_confirmed(repo, tmp_path, probe):
    _setup(repo, tmp_path, gates=("critic",))
    assert _triage(repo, "refuted", FIRST).exit == 0
    out = _triage(repo, "confirmed", probe)
    assert out.exit == FAIL, out
    assert "already refuted" in out.reason and FIRST in out.reason, out.reason
    events = _triaged(repo)
    assert len(events) == 1 and events[0].data["verdict"] == "refuted"


@pytest.mark.parametrize(
    ("settled", "replacement", "probe"),
    [
        ("refuted", "confirmed", "fixed in commit 4f2a9c1"),
        ("confirmed", "refuted", FIRST),
    ],
)
def test_changing_a_settled_verdict_requires_replace(repo, tmp_path, settled, replacement, probe):
    """DX-triage-overwrite-warning: a verdict flip needs advance, explicit consent."""
    _setup(repo, tmp_path, gates=("critic",))
    assert _triage(repo, settled, FIRST).exit == 0

    out = _triage(repo, replacement, probe)

    assert out.exit == 3, out
    assert f"already {settled}" in out.reason and "--replace" in out.reason, out.reason
    events = _triaged(repo)
    assert len(events) == 1 and events[0].data["verdict"] == settled


def test_any_settled_verdict_requires_replace_before_the_probe_is_rewritten(repo, tmp_path):
    """DX-triage-overwrite-warning: equal verdicts must not hide a wrong-target re-triage."""
    _setup(repo, tmp_path, gates=("critic",))
    assert _triage(repo, "refuted", FIRST).exit == 0

    out = _triage(repo, "refuted", "`pytest -k different-probe`: no such bug")

    assert out.exit == 3, out
    assert "already refuted" in out.reason and FIRST in out.reason, out.reason
    assert [e.data["verdict"] for e in _triaged(repo)] == ["refuted"]


def test_the_cli_also_refuses_an_unscoped_settled_retriage(repo, tmp_path):
    _setup(repo, tmp_path, gates=("critic",))
    assert _triage(repo, "refuted", FIRST).exit == 0

    code, out, err = run_cli(
        repo,
        "review",
        "triage",
        "T1",
        "--gate",
        "critic",
        "--finding",
        "1",
        "--refuted",
        "--probe",
        "`pytest -k different-probe`: no such bug",
    )

    assert code == 3, out + err
    assert "already refuted" in err and "--replace" in err
    assert [e.data["verdict"] for e in _triaged(repo)] == ["refuted"]


def test_a_checkable_probe_flips_it_and_the_text_names_what_was_replaced(repo, tmp_path):
    _setup(repo, tmp_path, gates=("critic",))
    assert _triage(repo, "refuted", FIRST).exit == 0
    out = _triage(repo, "confirmed", "fixed in commit 4f2a9c1", replace=True)
    assert out.exit == 0, out.reason
    assert "replaces the earlier verdict refuted" in out.data["text"], out.data["text"]
    assert [e.data["verdict"] for e in _triaged(repo)] == ["refuted", "confirmed"]


def test_the_cli_replace_flag_allows_the_same_explicit_flip(repo, tmp_path):
    _setup(repo, tmp_path, gates=("critic",))
    assert _triage(repo, "refuted", FIRST).exit == 0

    code, out, err = run_cli(
        repo,
        "review",
        "triage",
        "T1",
        "--gate",
        "critic",
        "--finding",
        "1",
        "--confirmed",
        "--probe",
        "fixed in commit 4f2a9c1",
        "--replace",
    )

    assert code == 0, out + err
    assert "replaces the earlier verdict refuted" in out


def test_a_first_confirmation_is_not_affected(repo, tmp_path):
    _setup(repo, tmp_path, gates=("critic",))
    out = _triage(repo, "confirmed", "p")
    assert out.exit == 0 and "replaces" not in out.data["text"]
