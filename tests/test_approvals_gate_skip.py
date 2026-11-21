"""The acceptance scenario: an agent skips a FAILED review gate with the operator's approval.

`ddflow gate skip` over a failed review gate is the operator's override. An agent is refused,
and the refusal files an expiring request (auto_request) and names its id; a PERSON answers it
(`ddflow approvals approve`, ssh works); the agent re-runs with `--approval ID` and the skip is
recorded with who approved, by which channel and level, and the digest.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli

from ddflow.core.handlers.asks import asks_of
from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.services import approval as AP

SKIP = ("gate", "skip", "T1", "critic", "--reason", "the reviewer is down")


@pytest.fixture(autouse=True)
def _a_person(monkeypatch):
    for var in ("DDFLOW_AGENT", *AP.HARNESS_MARKERS):
        monkeypatch.delenv(var, raising=False)


@pytest.fixture
def proj(repo):
    run_cli(repo, "init")
    run_cli(repo, "task", "add", "T1", "--title", "T1 fixture", "--globs", "t.py")
    run_cli(repo, "task", "add", "T2", "--title", "T2 fixture", "--globs", "u.py")
    for item in ("T1", "T2"):
        code, _o, err = run_cli(
            repo, "gate", "record", item, "critic", "--outcome", "failed", "--reason", "findings"
        )
        assert code == 0, err
    return repo


def _state(repo):
    return fold(EventLog(repo, "probe").read_all(), strict=False)


def _approve(repo, ask_id):
    shown = _state(repo)
    digest = asks_of(shown)[ask_id]["digest"]
    code, _o, err = run_cli(repo, "approvals", "approve", ask_id, "--digest", digest[:12])
    assert code == 0, err


def _refusal_id(err: str) -> str:
    found = re.search(r"approval (Q[0-9a-f]+)", err)
    assert found, err
    return found.group(1)


def _skipped(repo, item="T1") -> dict | None:
    it = _state(repo).items[item]
    runs = [r for r in it.runs_of("critic") if r.outcome == "skipped"]
    return runs[-1].evidence if runs else None


def test_an_agent_is_refused_and_the_refusal_files_the_request(proj):
    code, _o, err = run_cli(proj, *SKIP, agent="bot")
    assert code == 3 and "operator's" in err and "--approval" in err, err
    ask_id = _refusal_id(err)
    row = asks_of(_state(proj))[ask_id]
    assert row["verb"] == "gate.skip.failed_review" and row["requested_by"] == "bot"
    assert row["state"] == "pending" and "critic" in row["text"] and "T1" in row["text"]
    assert _skipped(proj) is None
    again = run_cli(proj, *SKIP, agent="bot")[2]
    assert _refusal_id(again) == ask_id and len(asks_of(_state(proj))) == 1  # the same request


def test_the_whole_scenario_with_an_approval(proj):
    ask_id = _refusal_id(run_cli(proj, *SKIP, agent="bot")[2])
    _approve(proj, ask_id)
    code, out, err = run_cli(proj, *SKIP, "--approval", ask_id, agent="bot")
    assert code == 0, (out, err)
    stamp = _skipped(proj)["approval"]
    assert stamp["ask"] == ask_id and stamp["proxy"] == "bot" and stamp["level"] == 1
    assert stamp["approved_by"] and stamp["via"] == "cli"
    # B97106be46a: an approved skip is NOT the not-gated case (the ask id is in the
    # evidence), so the not-gated note stays gone -- guarded (roborev job 3681).
    assert "not gated" not in out + err, (out, err)
    # spent: a second use is refused in test_approvals_consume (the gate is skipped now, so a
    # second skip is no longer the operator's override at all)
    assert asks_of(_state(proj))[ask_id]["used"] == 1


def test_the_approval_does_not_stretch_to_another_item(proj):
    ask_id = _refusal_id(run_cli(proj, *SKIP, agent="bot")[2])
    _approve(proj, ask_id)
    other_item = run_cli(proj, "gate", "skip", "T2", "critic", "--reason", "r",
                         "--approval", ask_id, agent="bot")  # fmt: skip
    assert other_item[0] == 3 and "other state" in other_item[2]
    assert _skipped(proj) is None and _skipped(proj, "T2") is None


def test_a_changed_gate_state_needs_a_new_approval(proj):
    ask_id = _refusal_id(run_cli(proj, *SKIP, agent="bot")[2])
    _approve(proj, ask_id)
    log = EventLog(proj, "someone")  # a new failed round: the state the person approved is gone
    log.append(
        "gate.failed", "T1", {"gate": "critic", "by": "m", "reason": "again", "evidence": {}}
    )
    code, _o, err = run_cli(proj, *SKIP, "--approval", ask_id, agent="bot")
    assert code == 3 and "other state" in err


def test_an_unapproved_id_does_not_get_through_but_a_successor_agent_can(proj):
    ask_id = _refusal_id(run_cli(proj, *SKIP, agent="bot")[2])
    pending = run_cli(proj, *SKIP, "--approval", ask_id, agent="bot")
    assert pending[0] == 3 and "not answered" in pending[2]
    _approve(proj, ask_id)
    successor = run_cli(proj, *SKIP, "--approval", ask_id, agent="thief")
    assert successor[0] == 0 and _skipped(proj) is not None  # B86be969daf: a successor may spend


def test_an_agent_cannot_approve_its_own_request_to_get_through(proj):
    ask_id = _refusal_id(run_cli(proj, *SKIP, agent="bot")[2])
    digest = asks_of(_state(proj))[ask_id]["digest"]
    code, _o, err = run_cli(proj, "approvals", "approve", ask_id, "--digest", digest[:12],
                            agent="bot")  # fmt: skip
    assert code == 3
    log = EventLog(proj, "bot")  # and a hand-written answer approves nothing
    log.append("ask.answered", ask_id, {"id": ask_id, "outcome": "approved", "digest": digest,
                                        "by": "me", "human": True})  # fmt: skip
    code, _o, err = run_cli(proj, *SKIP, "--approval", ask_id, agent="bot")
    assert code == 3 and "source" in err
    assert _skipped(proj) is None


def test_a_person_at_a_terminal_is_unchanged(proj):
    code, out, err = run_cli(proj, *SKIP)
    assert code == 0, (out, err)
    assert "approval" not in (_skipped(proj) or {})
    # B97106be46a: the person's skip of a still-failed review gate says WHICH case it is
    # too -- here, the operator's own override; no agent can reach this text (refused first).
    assert "the operator's own override" in out + err, (out, err)


def test_skipping_a_gate_that_is_not_a_failed_review_says_it_was_not_gated(proj):
    """B97106be46a: a skip that is NOT the operator's failed-review override proceeds, and the
    output says so -- 'skip (not gated)' -- instead of printing nothing about the approval
    dimension. The gate has no runs at all, so there is no request id either way."""
    code, _o, err = run_cli(proj, "task", "add", "T3", "--title", "T3 fixture", "--globs", "v.py")
    assert code == 0, err
    code, out, err = run_cli(
        proj, "gate", "skip", "T3", "rubber_duck", "--reason", "docs only", agent="bot"
    )
    assert code == 0, (out, err)
    assert "T3.rubber_duck = skipped" in out, out
    assert "not gated" in out + err, out + err
    assert "no approval request was filed" in out + err, (
        out + err
    )  # not the operator's override: nothing was asked of anyone


def test_the_not_gated_note_does_not_need_a_reviewer_gate_or_an_agent_marker(proj):
    """B97106be46a (first critic round): the reporter ran a plain `ddflow gate skip`, and the
    first guard printed the note only for a reviewer gate with an agent marker -- a person's
    skip, and a skip of a gate with no reviewer at all, were silent again. Every non-refused,
    non-stamped skip must say which case it is, whoever is skipping whichever gate."""
    code, _o, err = run_cli(proj, "task", "add", "T4", "--title", "T4 fixture", "--globs", "w.py")
    assert code == 0, err
    # research carries no reviewer: the note cannot require one.
    code, out, err = run_cli(proj, "gate", "skip", "T4", "research", "--reason", "read")
    assert code == 0, (out, err)
    assert "not gated" in out + err, (out, err)
    assert "no approval request was filed" in out + err, (out, err)
    # a person (no --agent, no env markers): the note cannot require one either.
    code, out, err = run_cli(proj, "gate", "skip", "T4", "rubber_duck", "--reason", "docs")
    assert code == 0, (out, err)
    assert "not gated" in out + err, (out, err)
    assert "no approval request was filed" in out + err, (out, err)


def test_a_hand_recorded_skipped_outcome_is_the_not_gated_case_too(proj):
    """B97106be46a (second critic round): `gate record --outcome skipped` reaches
    `record()` with ``skip=False``, but the api treats the call as a skip (``hard_skip``)
    and writes ``result`` as 'skipped' -- the note must key off that, or this path is
    the same silent skip the bug reported."""
    code, _o, err = run_cli(proj, "task", "add", "T5", "--title", "T5 fixture", "--globs", "x.py")
    assert code == 0, err
    code, out, err = run_cli(
        proj, "gate", "record", "T5", "rubber_duck", "--outcome", "skipped", "--reason", "docs"
    )
    assert code == 0, (out, err)
    assert "not gated" in out + err, (out, err)
    assert "no approval request was filed" in out + err, (out, err)


def test_the_request_can_also_be_filed_by_hand(proj):
    code, out, err = run_cli(proj, "--json", "approvals", "request", "gate.skip.failed_review",
                             "--item", "T1", "--target", "critic", "--reason", "needed",
                             agent="bot")  # fmt: skip
    assert code == 0, err
    ask_id = json.loads(out)["id"]
    _approve(proj, ask_id)
    code, _o, err = run_cli(proj, "gate", "skip", "T1", "critic", "--reason", "r",
                            "--approval", ask_id, agent="bot")  # fmt: skip
    assert code == 0, err  # a request filed by hand is the same command a skip rebuilds
    assert _skipped(proj)["approval"]["ask"] == ask_id
