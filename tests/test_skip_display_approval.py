"""B2fdc79eed6: an approved skip shows its approval and the failure counts."""

from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli

from ddflow.config import LogConfig
from ddflow.core import blobref as B
from ddflow.core.handlers.asks import asks_of
from ddflow.core.model import fold
from ddflow.infra.blobstore import BlobStore
from ddflow.infra.log import EventLog
from ddflow.services import approval as AP


@pytest.fixture(autouse=True)
def _a_person(monkeypatch):
    for var in ("DDFLOW_AGENT", *AP.HARNESS_MARKERS):
        monkeypatch.delenv(var, raising=False)


def _approved_skip(repo, evidence, *, log_cfg=None):
    run_cli(repo, "init")
    run_cli(repo, "task", "add", "T1", "--title", "T1 fixture", "--globs", "t.py")
    failure = EventLog(repo, "probe", log_cfg=log_cfg).append(
        "gate.failed",
        "T1",
        {
            "gate": "critic",
            "by": "model",
            "reason": "baseline-red failures",
            "evidence": evidence,
        },
    )
    skip = ("gate", "skip", "T1", "critic", "--reason", "known baseline failures")
    refused = run_cli(repo, *skip, agent="bot")
    assert refused[0] == 3, refused
    found = re.search(r"approval (Q[0-9a-f]+)", refused[2])
    assert found, refused[2]
    approval = found.group(1)
    state = fold(EventLog(repo, "probe").read_all(), strict=False)
    digest = asks_of(state)[approval]["digest"]
    assert run_cli(repo, "approvals", "approve", approval, "--digest", digest[:12])[0] == 0
    assert run_cli(repo, *skip, "--approval", approval, agent="bot")[0] == 0
    return approval, failure


def _status_texts(repo):
    for args in (("show", "T1"), ("gate", "status", "T1")):
        code, out, err = run_cli(repo, *args)
        assert code == 0, out + err
        yield out + err


@pytest.mark.parametrize(
    ("baseline", "known_red"),
    [
        (
            {
                "red": True,
                "still_failing": ["tests/a.py::test_a", "tests/b.py::test_b"],
            },
            "2 known red",
        ),
        (
            {"red": False, "ids": ["old-a", "old-b", "old-c"], "still_failing": []},
            "0 known red",
        ),
    ],
    ids=["two_known_red", "zero_known_red"],
)
def test_b2fdc79eed6_show_and_gate_status_name_the_approval_and_counts(repo, baseline, known_red):
    approval, _ = _approved_skip(
        repo,
        {
            "failed_tests": ["tests/a.py::test_a", "tests/b.py::test_b"],
            "failed_tests_more": 1,
            "baseline": baseline,
        },
    )

    for text in _status_texts(repo):
        assert f"skipped under approval {approval} (3 failed, {known_red})" in text, text


def test_b2fdc79eed6_count_free_review_failure_does_not_fabricate_zeros(repo):
    approval, _ = _approved_skip(repo, {"chunk_findings": ["a finding"]})

    for text in _status_texts(repo):
        assert f"skipped under approval {approval}" in text, text
        assert "0 failed" not in text and "0 known red" not in text, text


@pytest.mark.parametrize(
    ("evidence", "counts", "blobbed"),
    [
        (
            {"failed_tests": 3, "baseline": {"still_failing": ["tests/a.py::test_a"]}},
            "failed count unavailable, 1 known red",
            False,
        ),
        (
            {
                "failed_tests": "tests/a.py::test_a",
                "baseline": {"still_failing": ["tests/a.py::test_a"]},
            },
            "failed count unavailable, 1 known red",
            True,
        ),
        (
            {"failed_tests": ["tests/a.py::test_a"], "baseline": {"still_failing": 2}},
            "1 failed, known-red count unavailable",
            False,
        ),
        (
            {
                "failed_tests": ["tests/a.py::test_a"],
                "baseline": {"ids": "tests/a.py::test_a"},
            },
            "1 failed, known-red count unavailable",
            True,
        ),
        (
            {"failed_tests": ["tests/a.py::test_a"], "failed_tests_more": True},
            "failed count unavailable",
            False,
        ),
        (
            {"failed_tests": ["tests/a.py::test_a"], "failed_tests_more": -1},
            "failed count unavailable",
            False,
        ),
        ({"failed_tests": None}, None, False),
        (
            {"failed_tests": ["tests/a.py::test_a"], "failed_tests_more": None},
            "1 failed",
            False,
        ),
        ({"failed_tests": None, "failed_tests_more": 2}, "2 failed", False),
    ],
    ids=[
        "failed_int",
        "blobbed_failed_string",
        "still_failing_int",
        "blobbed_ids_string",
        "failed_more_bool",
        "failed_more_negative",
        "failed_null",
        "failed_more_null",
        "failed_null_more",
    ],
)
def test_b2fdc79eed6_count_values_do_not_fabricate_totals(repo, evidence, counts, blobbed):
    log_cfg = (
        LogConfig(
            evidence_blobs=True,
            evidence_blob_keys=list(evidence),
            evidence_blob_min_bytes=1,
        )
        if blobbed
        else None
    )
    approval, _ = _approved_skip(repo, {"chunk_findings": ["fixture"]})
    log = EventLog(repo, "probe", log_cfg=log_cfg)
    failure = log.append(
        "gate.failed",
        "T1",
        {
            "gate": "critic",
            "by": "model",
            "reason": "malformed failure evidence",
            "evidence": evidence,
        },
    )
    log.append(
        "gate.skipped",
        "T1",
        {
            "gate": "critic",
            "by": "bot",
            "reason": "known baseline failures",
            "evidence": {"approval": {"ask": approval}},
        },
    )
    if blobbed:
        assert all(B.is_stub(failure.data["evidence"][key]) for key in evidence)

    for text in _status_texts(repo):
        shown = f"skipped under approval {approval}"
        if counts is None:
            assert shown in text and f"{shown} (" not in text, text
        else:
            assert f"{shown} ({counts})" in text, text


def test_b2fdc79eed6_blobbed_counts_are_read_back(repo):
    log_cfg = LogConfig(
        evidence_blobs=True,
        evidence_blob_keys=["failed_tests", "failed_tests_more", "baseline"],
        evidence_blob_min_bytes=1,
    )
    baseline = {"red": True, "still_failing": ["tests/a.py::test_a"]}
    approval, failure = _approved_skip(
        repo,
        {
            "failed_tests": ["tests/a.py::test_a"],
            "failed_tests_more": 2,
            "baseline": baseline,
        },
        log_cfg=log_cfg,
    )
    evidence = failure.data["evidence"]
    assert all(
        B.is_stub(evidence[key]) for key in ("failed_tests", "failed_tests_more", "baseline")
    )

    for text in _status_texts(repo):
        assert f"skipped under approval {approval} (3 failed, 1 known red)" in text, text


def test_b2fdc79eed6_unavailable_blob_does_not_fabricate_a_zero_count(repo):
    log_cfg = LogConfig(
        evidence_blobs=True,
        evidence_blob_keys=["failed_tests", "baseline"],
        evidence_blob_min_bytes=1,
    )
    approval, failure = _approved_skip(
        repo,
        {
            "failed_tests": ["tests/a.py::test_a"],
            "baseline": {"red": True, "still_failing": ["tests/a.py::test_a"]},
        },
        log_cfg=log_cfg,
    )
    BlobStore(repo).remove(failure.data["evidence"]["baseline"][B.KEY])

    for text in _status_texts(repo):
        assert f"skipped under approval {approval} (1 failed, known-red count unavailable)" in (
            text
        ), text


def test_b2fdc79eed6_unavailable_approval_is_not_rendered_as_absent(repo):
    _approved_skip(repo, {"failed_tests": ["tests/a.py::test_a"]})
    EventLog(repo, "probe").append(
        "gate.skipped",
        "T1",
        {
            "gate": "critic",
            "by": "bot",
            "reason": "replacement skip",
            "evidence": {
                "approval": {B.KEY: f"sha256:{'0' * 64}", "bytes": 1},
            },
        },
    )

    for text in _status_texts(repo):
        assert "skipped under an approval (record unavailable)" in text, text
        assert "skipped under approval Q" not in text, text
