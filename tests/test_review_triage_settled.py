"""`review triage` keeps a settled verdict and wants evidence for a confirmation (B9ce0128a19).

RS-restart-finding: `review triage <item> --gate critic --finding N --confirmed --probe x` was
accepted for findings already settled as refuted, and rewrote them as confirmed (4 refuted / 4
confirmed became 0 / 8) -- the first verdict and its probe silently replaced, on a probe that
names no test and no command. A settled finding now stays as it is, and a confirmation's probe
must be something that can be checked.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from test_review_triage_gate import _in_repo, _setup, _triaged  # noqa: F401

import ddflow.api.review as api

FAIL = 1


def _triage(repo, verdict, probe, gate="critic"):
    return api.triage(repo, "T1", gate=gate, finding=1, verdict=verdict, probe=probe)


def test_a_settled_finding_is_not_rewritten_by_a_second_triage(repo, tmp_path):
    _setup(repo, tmp_path, gates=("critic",))
    assert _triage(repo, "refuted", "ran pytest tests/test_a.py -k one: it passes").exit == 0
    out = _triage(repo, "confirmed", "fixed in commit 4f2a9c1 and tests/test_review_triage_gate.py::test_explicit_gate_is_unchanged")
    assert out.exit == FAIL, out
    assert "already" in out.reason and "refuted" in out.reason, out.reason
    assert "ran pytest" in out.reason  # the first verdict's probe stays visible
    events = _triaged(repo)
    assert len(events) == 1 and events[0].data["verdict"] == "refuted"


def test_the_same_verdict_and_probe_again_is_harmless(repo, tmp_path):
    _setup(repo, tmp_path, gates=("critic",))
    probe = "ran pytest tests/test_a.py -k one: it passes"
    assert _triage(repo, "refuted", probe).exit == 0
    again = _triage(repo, "refuted", probe)
    assert again.exit == 0 and len(_triaged(repo)) == 1, again


@pytest.mark.parametrize("probe", ["x", "done", "fixed it"])
def test_a_confirmation_that_names_no_test_and_no_command_is_refused(repo, tmp_path, probe):
    _setup(repo, tmp_path, gates=("critic",))
    out = _triage(repo, "confirmed", probe)
    assert out.exit == FAIL and "--confirmed" in out.reason, out
    assert _triaged(repo) == []


@pytest.mark.parametrize(
    "probe",
    [
        "fixed in 4f2a9c1",
        "tests/test_x.py changed and reran",
        "ran pytest -k expr and it passes now",
    ],
)
def test_a_confirmation_with_checkable_evidence_is_accepted(repo, tmp_path, probe):
    _setup(repo, tmp_path, gates=("critic",))
    assert _triage(repo, "confirmed", probe).exit == 0, probe
