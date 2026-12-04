"""MEM-retrieval-api: ONE budgeted retrieval over what the project remembers about a piece of
work, used by the claim and gate-status doors and by `ddflow recall --item`.

Lessons reached an agent by BM25 on the task text only (1 of 132 has globs), never at claim
and never in a gate prompt; memories and research notes never reached a door at all. The
retrieval ranks deterministic matches first (files, then tags), then the text score, drops to
the door's budget, and ALWAYS says what it left out. Guidance (rules, decisions) goes through
`guidance.inject`, wrapped, not forked.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli

from ddflow.config import Config
from ddflow.core.budget import Budget
from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.surfaces.mcp import Server

WHY = "a rotation without a flush lost writes in the zebra cache"


def _rt():
    from ddflow.services.guidance import retrieve

    return retrieve


def _project(repo: Path) -> EventLog:
    assert run_cli(repo, "init")[0] == 0
    log = EventLog(repo, "a1")
    log.append(
        "task.added",
        "T1",
        {"title": "rotate the zebra cache", "kind": "task", "globs": ["src/zebra/*"]},
    )
    return log


def _lesson(log: EventLog, lid: str, **data) -> None:
    log.append("lesson.recorded", lid, {"title": f"title of {lid}", **data})


def _state(repo: Path):
    return fold(EventLog(repo).read_all(), strict=False)


def _claim_text(repo: Path) -> str:
    code, out, err = run_cli(repo, "claim", "T1", "--no-worktree", agent="a1")
    assert code == 0, err
    return out


def test_an_item_touching_a_globbed_lesson_gets_it_at_claim(repo):
    log = _project(repo)
    _lesson(log, "L-glob", rule="flush before you rotate", globs=["src/zebra/*"])
    _lesson(log, "L-elsewhere", rule="unrelated", globs=["docs/**"])
    out = _claim_text(repo)
    assert "L-glob" in out and "flush before you rotate" in out, out
    assert "L-elsewhere" not in out.split("left out")[0], out


def test_a_lesson_with_no_rule_shows_its_why_at_claim(repo):
    log = _project(repo)
    _lesson(log, "L-why", why=WHY, globs=["src/zebra/*"])
    assert WHY in _claim_text(repo)


def test_the_claim_block_always_says_what_it_left_out(repo):
    log = _project(repo)
    _lesson(log, "L-one", rule="flush first", globs=["src/zebra/*"])
    out = _claim_text(repo)
    assert "left out: nothing" in out, out


def test_a_small_budget_drops_the_lowest_ranked_and_names_what_it_dropped():
    from ddflow.core.records import Lesson, State

    st = State()
    for i in range(12):
        st.lessons[f"L{i:02d}"] = Lesson(
            id=f"L{i:02d}", title=f"lesson {i}", rule="flush the cache " * 8, globs=["src/zebra/*"]
        )
    budget = Budget(300, "tokens")
    got = _rt().retrieve(Config(), st, globs=["src/zebra/x.py"], budget=budget)
    assert 0 < len(got.shown) < 12
    assert got.left_out and set(got.left_out).isdisjoint(got.shown)
    assert "left out: " in got.text and got.left_out[0].split(":")[-1] in got.text
    assert budget.cost(got.text) <= budget.limit, budget.cost(got.text)  # the wrapper counts too
    # one ranked order: what was left out ranks below everything shown
    ranked = [f"lesson:L{i:02d}" for i in range(12)]
    assert [c for c in ranked if c in got.shown + got.left_out] == list(got.shown + got.left_out)


def test_trimmed_guidance_is_named_once_and_not_shown(repo):
    log = _project(repo)
    for i in range(8):
        log.append(
            "decision.recorded",
            f"D{i}",
            {
                "title": f"zebra rule {i}",
                "decision": "rotate by size " * 60,
                "globs": ["src/zebra/*"],
            },
        )
    st = _state(repo)
    got = _rt().retrieve(Config(), st, globs=["src/zebra/*"], budget=Budget(400, "tokens"))
    dropped = [c.split(":")[1] for c in got.left_out if c.startswith("decision:")]
    assert dropped, got.text
    assert not any(f"[{d}]" in got.text.split("left out:")[0] for d in dropped), got.text
    assert got.text.count("left out:") == 1 and "more cut to the budget" not in got.text


def test_a_related_lesson_with_no_globs_is_found_by_its_text(repo):
    log = _project(repo)
    _lesson(log, "L-text", rule="flush the zebra cache before you rotate it")
    _lesson(log, "L-grocery", rule="buy eggs and milk before the store closes")
    got = _rt().retrieve(
        Config(), _state(repo), globs=["src/zebra/*"], text="rotate the zebra cache"
    )
    assert "lesson:L-text" in got.shown and "lesson:L-grocery" not in got.shown, got.text


def test_memories_and_research_notes_that_match_are_carried_too(repo):
    log = _project(repo)
    log.append(
        "memory.recorded",
        "M-zebra",
        {"text": "the zebra cache lives on the scratch disk, rotate it there"},
    )
    log.append(
        "research.recorded",
        "R-zebra",
        {
            "question": "does rotating the zebra cache lose writes?",
            "claim": "rotating the zebra cache without a flush loses writes",
            "verdict": "CONFIRMED",
        },
    )
    got = _rt().retrieve(Config(), _state(repo), globs=[], text="rotate the zebra cache")
    assert "memory:M-zebra" in got.shown and "research:R-zebra" in got.shown, got.text


def test_what_the_session_already_saw_is_not_repeated(repo):
    log = _project(repo)
    _lesson(log, "L-seen", rule="flush first", globs=["src/zebra/*"])
    _lesson(log, "L-new", rule="rotate by size", globs=["src/zebra/*"])
    got = _rt().retrieve(Config(), _state(repo), globs=["src/zebra/*"], seen=frozenset({"L-seen"}))
    assert "lesson:L-new" in got.shown and "lesson:L-seen" not in got.shown


def test_the_gate_prompt_carries_the_same_retrieval(repo):
    log = _project(repo)
    _lesson(log, "L-gate", rule="flush before you rotate", globs=["src/zebra/*"])
    assert run_cli(repo, "claim", "T1", "--no-worktree", agent="a1")[0] == 0
    code, out, err = run_cli(repo, "gate", "status", "T1", agent="a1")
    assert code == 0, err
    assert "L-gate" in out and "left out:" in out, out


def test_recall_with_an_item_returns_the_index_and_the_left_out_line(repo):
    log = _project(repo)
    _lesson(log, "L-recall", rule="flush before you rotate", globs=["src/zebra/*"])
    code, out, err = run_cli(repo, "recall", "--item", "T1", "--json")
    assert code == 0, err
    body = json.loads(out)
    assert "lesson:L-recall" in body["shown"] and "left_out" in body, body
    code, out, err = run_cli(repo, "recall", "--item", "T1")
    assert code == 0 and "L-recall" in out and "left out:" in out, out


@pytest.mark.parametrize(
    ("tool", "extra"),
    [("ddflow_memory", {"action": "recall"}), ("ddflow_recall", {})],
    ids=["family", "flat"],
)
def test_mcp_recall_with_an_item_preserves_the_populated_retrieval(repo, tool, extra):
    log = _project(repo)
    _lesson(log, "L-mcp-recall", rule="flush before you rotate", globs=["src/zebra/*"])
    reply = Server(repo).handle(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": tool, "arguments": {"item": "T1", **extra}},
        }
    )
    result = reply["result"]
    assert not result.get("isError"), result
    body = json.loads(result["content"][0]["text"])
    assert "lesson:L-mcp-recall" in body["shown"]
    assert isinstance(body["left_out"], list)
    assert "text" not in body
