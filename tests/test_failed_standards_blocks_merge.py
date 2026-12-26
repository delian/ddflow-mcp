"""A failed `standards` review holds merge and complete as a failed critic does (Bcd35fd2ec6;
operator, Q0c6f1e1136: "block merge and complete"). It names no `reviewer` in its definition, and the
blocker asked only gates that do, so the item landed without a word."""

from __future__ import annotations

import pytest
from conftest import run_cli
from test_stop_protocol import AGENT, _as, _item
from test_stop_protocol_stop import _ready_to_land

BLOCK = "failed with findings not re-reviewed"


def _record(repo, outcome, *more, gate="standards"):
    args = ("--outcome", outcome, "--reason", "what roborev said", *more)
    got = run_cli(repo, "gate", "record", "T1", gate, *args)
    assert got[0] == 0, got


def _merge(repo):
    code, out, err = _as(repo, AGENT, "merge", "T1")
    return code, " ".join((out + err).split())


@pytest.fixture
def ready(repo):
    _ready_to_land(repo)
    return repo


@pytest.mark.parametrize("gate", ["standards", "critic"])
def test_a_failed_review_holds_merge_and_complete(ready, gate):
    _record(ready, "failed", gate=gate)
    code, text = _merge(ready)
    assert code == 3 and BLOCK in text and gate in text, text
    assert not _item(ready).merged_sha
    check = _as(ready, AGENT, "complete", "T1", "--check", "--model", "claude-opus-5")
    assert check[0] == 1 and BLOCK in check[2], check


def test_the_refusal_says_what_answers_a_standards_failure(ready):
    _record(ready, "failed", "--reviewer-model", "gemini-3-pro")
    text = _merge(ready)[1]
    assert "gate record T1 standards --outcome passed" in text and "gemini-3-pro" in text, text
    assert "ddflow review triage" not in text and "ddflow review T1" not in text, text


@pytest.mark.parametrize("gate", ["standards", "critic"])
@pytest.mark.parametrize("later", ["unavailable", "partial"])
def test_an_outage_after_the_failure_does_not_answer_it(ready, gate, later):
    """It replaces the gate's record, not the verdict: the item stays held."""
    _record(ready, "failed", gate=gate)
    _record(ready, later, gate=gate)
    code, text = _merge(ready)
    assert code == 3 and BLOCK in text and gate in text, text


def test_a_clean_review_of_the_fix_opens_the_merge_again(ready):
    _record(ready, "failed", "--reviewer-model", "gemini-3-pro")
    _record(ready, "passed", "--reviewer-model", "gemini-3-pro")
    code, text = _merge(ready)
    assert code == 0 and _item(ready).merged_sha, text


def test_a_persons_skip_opens_it_too(ready):
    _record(ready, "failed")
    assert run_cli(ready, "gate", "skip", "T1", "standards", "--reason", "a false finding")[0] == 0
    code, text = _merge(ready)
    assert code == 0 and _item(ready).merged_sha, text


def test_both_kinds_of_failure_are_named_each_with_its_own_way_out(ready):
    _record(ready, "failed")
    _record(ready, "failed", gate="critic")
    text = _merge(ready)[1]
    assert "critic (" in text and "standards (" in text, text
    assert "ddflow review triage T1" in text and "gate record T1 standards" in text, text
    assert "For critic: fix, then settle" in text, text  # there is nothing to triage on standards
