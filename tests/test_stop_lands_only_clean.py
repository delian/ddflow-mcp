"""B1af15cdf54: `ddflow stop` pauses and lands nothing. Under `[lease].stop_lands = clean`
it lands only work nobody is waiting on: an item with a pending approval or question, a
stale reviewer gate, any warning `complete --check` prints, or a note from the agent that
is leaving is still paused, and the row says what is owed."""

from __future__ import annotations

import json

import pytest
from conftest import run_cli
from test_stop_protocol import AGENT, NOTE, ROOT, _as, _git, _item, _kinds
from test_stop_protocol_stop import _ready_to_land, _stop, _tool

from ddflow.api import lifecycle as A
from ddflow.api.lifecycle import leaving as P

STALE = "passed on a different tree"


def _not_landed(repo, tree, item="T1") -> None:
    it = _item(repo, item)
    assert it.state == "open" and not it.merged_sha and it.lease is None
    assert tree.is_dir() and not (repo / "a.py").exists()
    assert "item.completed" not in _kinds(repo, item)
    assert "worktree.merged" not in _kinds(repo, item)


def _stale_review(repo, item="T1"):
    """Ready to land, then the reviewed file changes and every gate but the two reviews is
    recorded again: what `complete --check` calls "passed on a different tree"."""
    tree = _ready_to_land(repo, item)
    (tree / "a.py").write_text("x = 1\n\n\ndef new_behaviour():\n    return 2\n")
    _git(tree, "commit", "-qam", "a change after the review")
    code, out, err = run_cli(repo, "--json", "gate", "status", item)
    assert code == 0, out + err
    for gate in json.loads(out)["pipeline"]:
        if gate not in ("rubber_duck", "critic", "merge"):
            args = ["--outcome", "passed", "--evidence", f"{gate} again"]
            assert run_cli(repo, "gate", "record", item, gate, *args)[0] == 0
    code, out, err = _as(repo, AGENT, "complete", item, "--check", "--model", "claude-opus-5")
    assert STALE in out + err, out + err  # the fixture is the incident's state
    return tree


def _ask(repo, *argv) -> str:
    code, out, err = _as(repo, AGENT, "--json", "approvals", *argv)
    assert code == 0, out + err
    return json.loads(out)["id"]


def test_stop_pauses_an_item_whose_reviewer_gate_is_stale(repo):
    tree = _stale_review(repo)
    code, body, err = _stop(repo)
    assert code == 0, (body, err)
    assert body["paused"] == ["T1"] and body["completed"] == []
    assert STALE in body["actions"][0]["why"]
    _not_landed(repo, tree)


def test_stop_over_mcp_pauses_an_item_whose_reviewer_gate_is_stale(repo):
    tree = _stale_review(repo)
    body = _tool(repo, "ddflow_stop", model="claude-opus-5")
    assert body["paused"] == ["T1"] and body["completed"] == []
    _not_landed(repo, tree)


def test_stop_pauses_an_item_with_a_pending_approval_and_names_it(repo):
    tree = _ready_to_land(repo)
    ask = _ask(
        repo, "request", "gate.skip.failed_review", "--item", "T1", "--target", "critic",
        "--reason", "one more round",
    )  # fmt: skip
    code, body, err = _stop(repo)
    assert code == 0, (body, err)
    assert body["paused"] == ["T1"] and body["completed"] == []
    assert ask in body["actions"][0]["why"]
    _not_landed(repo, tree)
    assert f"approval {ask}" in _item(repo).paused["owed"]


def test_stop_pauses_an_item_with_an_open_question(repo):
    tree = _ready_to_land(repo)
    ask = _ask(repo, "question", "land it or hold it?", "--item", "T1", "--key", "k1")
    code, body, err = _stop(repo)
    assert code == 0, (body, err)
    assert body["paused"] == ["T1"] and ask in body["actions"][0]["why"]
    _not_landed(repo, tree)


def test_stop_with_a_note_pauses_and_lands_nothing(repo):
    """The second sighting: `ddflow stop --note "..."` was called for a pause."""
    tree = _ready_to_land(repo)
    code, body, err = _stop(repo, "--note", NOTE)
    assert code == 0, (body, err)
    assert body["paused"] == ["T1"] and body["completed"] == []
    assert "a stop with a note is a pause" in body["actions"][0]["why"]
    _not_landed(repo, tree)
    assert NOTE in _item(repo).paused["note"]


def test_stop_lands_nothing_by_default_and_says_how_to_land(repo):
    tree = _ready_to_land(repo, lands="")  # every gate passed, nobody asked, no note
    code, body, err = _stop(repo)
    assert code == 0, (body, err)
    assert body["paused"] == ["T1"] and body["completed"] == []
    why = body["actions"][0]["why"]
    assert "stop_lands = never" in why and "ddflow merge T1" in why
    _not_landed(repo, tree)


def test_the_default_holds_over_mcp_too(repo):
    tree = _ready_to_land(repo, lands="")
    body = _tool(repo, "ddflow_stop", model="claude-opus-5")
    assert body["paused"] == ["T1"] and body["completed"] == []
    _not_landed(repo, tree)


def test_the_knob_is_never_unless_set_and_takes_the_environment(repo, monkeypatch):
    from ddflow.config import Config

    assert Config().lease.stop_lands == "never"
    _ready_to_land(repo, lands="")
    monkeypatch.setenv("DDFLOW_LEASE_STOP_LANDS", "clean")
    assert Config.load(repo).lease.stop_lands == "clean"


def test_the_knob_refuses_a_value_it_does_not_know(repo):
    _ready_to_land(repo)
    assert run_cli(repo, "config", "--set", "lease.stop_lands", "always")[0] != 0


def test_stop_says_it_will_land_before_it_does(repo):
    _ready_to_land(repo)
    said: list[str] = []
    seen_unmerged: list[bool] = []

    def say(line: str) -> None:
        said.append(line)
        seen_unmerged.append(not _item(repo).merged_sha)

    out = A.stop(repo, model="claude-opus-5", agent=AGENT, on_progress=say)
    assert out.data["completed"] == ["T1"], out.data
    assert "T1" in said[0] and "tries to land" in said[0] and "stop --auto" in said[0]
    assert seen_unmerged[0] is True  # said first, landed after


def test_an_ask_filed_after_merges_own_checks_still_holds_the_item_back(repo, monkeypatch):
    """The ask arrives after stop's verdict AND after merge's checks and proofs, at the last
    step before git lands the branch (the shard commit): merge asks its `hold` after it."""
    import importlib

    M = importlib.import_module("ddflow.api.lifecycle.merge")
    tree = _ready_to_land(repo)
    filed: list[str] = []
    real = M._commit_shards_before_merge

    def late(*args, **kwargs):
        real(*args, **kwargs)
        filed.append(_ask(repo, "question", "hold it?", "--item", "T1", "--key", "late"))

    monkeypatch.setattr(M, "_commit_shards_before_merge", late)
    out = A.stop(repo, model="claude-opus-5", agent=AGENT)
    assert filed, "the fixture never reached the landing"
    assert out.data["paused"] == ["T1"] and out.data["completed"] == [], out.data
    assert filed[0] in out.data["actions"][0]["why"]
    _not_landed(repo, tree)


def test_an_ask_filed_at_merges_last_progress_line_still_holds_the_item_back(repo):
    """`hold` is asked after merge's own "merging ..." line, the last thing before git."""
    tree = _ready_to_land(repo)
    filed: list[str] = []

    def say(line: str) -> None:
        if line.startswith("merging ") and not filed:
            filed.append(_ask(repo, "question", "hold it?", "--item", "T1", "--key", "last"))

    out = A.stop(repo, model="claude-opus-5", agent=AGENT, on_progress=say)
    assert filed, "merge never said it was merging"
    assert out.data["paused"] == ["T1"] and out.data["completed"] == [], out.data
    assert filed[0] in out.data["actions"][0]["why"]
    _not_landed(repo, tree)


def test_an_ask_filed_after_the_landing_holds_the_completion_back(repo, monkeypatch):
    """Landed by this stop, then asked about before `item.completed` is written: the item
    stays merged and open, paused with the ask named, and is not completed."""
    _ready_to_land(repo)
    filed: list[str] = []
    real = P._lost_now

    def late(repo_, ctx, item, *, landed=False):
        if landed and not filed:  # the last look before `complete`
            filed.append(_ask(repo, "question", "done?", "--item", "T1", "--key", "after"))
        return real(repo_, ctx, item, landed=landed)

    monkeypatch.setattr(P, "_lost_now", late)
    out = A.stop(repo, model="claude-opus-5", agent=AGENT)
    assert filed, "the fixture never reached the completion"
    assert out.data["paused"] == ["T1"] and out.data["completed"] == [], out.data
    assert filed[0] in out.data["actions"][0]["why"]
    it = _item(repo)
    assert it.merged_sha and it.state != "done" and "item.completed" not in _kinds(repo)


def test_merges_hold_is_not_asked_when_merge_refuses_earlier(repo):
    """`hold` is the last word, not the first: a merge another check refuses never asks it."""
    _ready_to_land(repo)
    asked: list[int] = []
    out = A.merge(repo, "NOPE", agent=AGENT, hold=lambda: asked.append(1) or "held")
    assert out.exit != 0 and asked == []


def test_a_blank_note_is_no_note(repo):
    """As `pause`, which refuses a blank note as missing: `--note ""` is a stop without one."""
    _ready_to_land(repo)
    code, body, err = _stop(repo, "--note", "  ")
    assert code == 0 and body["completed"] == ["T1"], (body, err)


@pytest.mark.parametrize(
    "path",
    [
        "ddflow/templates/drivers/implement-phase.md",
        "docs/ddflow/drivers/implement-phase.md",
        "ddflow/templates/prompts/help/manual.md",
    ],
)
def test_the_driver_says_what_stop_lands_and_what_it_pauses(path):
    text = " ".join((ROOT / path).read_text().split())
    assert "pending approval or question" in text
    assert "every gate passed on the tree" in text or "every gate has passed on the tree" in text


def test_the_help_of_stop_says_what_it_lands():
    code, out, err = run_cli(ROOT, "stop", "--help")
    text = " ".join((out + err).split())
    assert code == 0 and "lands nothing" in text  # --note
    code, out, err = run_cli(ROOT, "--help")
    assert "leave: pause what you hold" in " ".join((out + err).split())
