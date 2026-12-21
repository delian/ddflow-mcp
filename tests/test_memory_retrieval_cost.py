"""CM-cost-line: the retrieval index says what opening each hit costs, and the total.

Each index line ends with `~N tok` (the repo's one estimator, `core.budget.approx_tokens`, over
the whole record `ddflow show <id>` would open); one footer says `index N tok; full bodies M tok`.
The budget still bounds the whole block (the new text is counted), the left-out line is last."""

from __future__ import annotations

import json
import re

from ddflow.config import Config
from ddflow.core.budget import Budget, approx_tokens
from ddflow.core.plain import plain
from ddflow.core.records import Lesson, Memory, ResearchNote, State

FOOTER = re.compile(r"index (\d+) tok; full bodies (\d+) tok")
LINE_COST = re.compile(r"^- \[(?P<id>[^\]]+)\] .*~(?P<n>\d+) tok", re.M)


def _rt():
    from ddflow.services.guidance import retrieve

    return retrieve


def _state() -> State:
    st = State()
    st.lessons["L-a"] = Lesson(
        id="L-a",
        title="flush first",
        rule="flush the zebra cache before you rotate it",
        why="a rotation without a flush lost writes",
        how="call flush() then rotate()",
        globs=["src/zebra/*"],
    )
    st.memories["M-a"] = Memory(
        id="M-a", text="the zebra cache lives on the scratch disk", tags=["zebra"]
    )
    return st


def _got(budget=None):
    return _rt().retrieve(
        Config(), _state(), globs=["src/zebra/x.py"], tags=["zebra"], budget=budget
    )


def test_every_index_line_carries_its_fetch_cost():
    st = _state()
    st.research["R-a"] = ResearchNote(
        id="R-a",
        question="does rotating the zebra cache lose writes?",
        claim="rotating the zebra cache loses writes",
        verdict="CONFIRMED",
        tags=["zebra"],
        probe_output="x" * 4000,  # a short claim over a long record: the cost is the record's
    )
    got = _rt().retrieve(Config(), st, globs=["src/zebra/x.py"], tags=["zebra"])
    costs = {m["id"]: int(m["n"]) for m in LINE_COST.finditer(got.text)}
    assert set(costs) == {"L-a", "M-a", "R-a"}, got.text
    for rid, rec in (
        ("L-a", st.lessons["L-a"]),
        ("M-a", st.memories["M-a"]),
        ("R-a", st.research["R-a"]),
    ):
        assert costs[rid] == approx_tokens(
            json.dumps(plain(rec), sort_keys=True, default=str, ensure_ascii=False)
        )
    assert costs["R-a"] > 1000


def test_the_footer_totals_match_the_estimator_and_the_lines():
    got = _got()
    m = FOOTER.search(got.text)
    assert m, got.text
    index, full = int(m.group(1)), int(m.group(2))
    lines = [ln for ln in got.text.splitlines() if LINE_COST.match(ln)]
    assert index == sum(approx_tokens(ln) for ln in lines)
    assert full == sum(int(LINE_COST.match(ln)["n"]) for ln in lines)
    assert got.as_data()["cost"] == {"index": index, "full": full}


def test_the_left_out_line_stays_last_and_the_budget_still_holds():
    budget = Budget(300, "tokens")
    st = State()
    for i in range(12):
        st.lessons[f"L{i:02d}"] = Lesson(
            id=f"L{i:02d}", title=f"lesson {i}", rule="flush the cache " * 8, globs=["src/zebra/*"]
        )
    got = _rt().retrieve(Config(), st, globs=["src/zebra/x.py"], budget=budget)
    assert budget.cost(got.text) <= budget.limit, budget.cost(got.text)
    body = [ln for ln in got.text.splitlines() if ln.strip()]
    assert body[-1].startswith("- _left out:"), body[-1]
    shown_lines = [ln for ln in body if LINE_COST.match(ln)]
    assert len(shown_lines) == len([c for c in got.shown if c.startswith("lesson:")])


def test_no_hits_means_no_footer():
    got = _rt().retrieve(Config(), State(), globs=["src/zebra/x.py"])
    assert got.text == "" and got.as_data()["cost"] == {"index": 0, "full": 0}


def test_mcp_item_recall_carries_the_cost_within_its_bound(repo):
    import json
    import sys
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from test_memory_retrieval import _lesson, _project

    from ddflow.surfaces.mcp import Server

    log = _project(repo)
    _lesson(log, "L-cost", rule="flush before you rotate", globs=["src/zebra/*"])
    reply = Server(repo).handle(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "ddflow_recall", "arguments": {"item": "T1"}},
        }
    )
    result = reply["result"]
    assert not result.get("isError"), result
    text = result["content"][0]["text"]
    body = json.loads(text)
    assert set(body["cost"]) == {"index", "full"} and body["cost"]["full"] > 0, body
    assert len(text) < 2000, len(text)
