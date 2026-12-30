"""HYB-route-agent-questions: a lane's own question tool becomes a ddflow question, and a question
may carry a recommended option and a why. Fake harnesses only: each is the tool-call JSON its
pre-tool hook would receive. No agent, no network."""

from __future__ import annotations

import io
import json
from pathlib import Path

import pytest
from conftest import run_cli

from ddflow.api import approvals_harness as AH
from ddflow.config import Config
from ddflow.core.handlers.asks import asks_of
from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.services import harnessreg
from ddflow.services import question_route as QR
from ddflow.services.approvals import question as Q
from ddflow.services.swarm import lanehooks_check as LC

CLAUDE = {
    "tool_name": "AskUserQuestion",
    "tool_input": {
        "questions": [
            {
                "question": "Which store?",
                "header": "Store",
                "multiSelect": False,
                "options": [
                    {"label": "sqlite (Recommended)", "description": "x"},
                    {"label": "postgres", "description": "y"},
                ],
            }
        ]
    },
}
KILO = {
    "tool": "question",
    "args": {
        "questions": [
            {"question": "Which store?", "options": [{"label": "sqlite"}, {"label": "postgres"}]}
        ]
    },
}
CODEX = {
    "tool_name": "request_user_input",
    "tool_input": {
        "questions": [
            {
                "id": "a",
                "question": "Which store?",
                "options": [{"label": "sqlite"}, {"label": "postgres"}],
            }
        ]
    },
}
FAKES = {"claude": CLAUDE, "kilo": KILO, "opencode": KILO, "codex": CODEX}


@pytest.fixture(autouse=True)
def _a_person(monkeypatch):
    for var in ("DDFLOW_AGENT", "CLAUDECODE"):
        monkeypatch.delenv(var, raising=False)


def _asks(repo: Path) -> dict:
    return asks_of(fold(EventLog(repo, "x").read_all(), strict=False))


def test_each_intercepting_harness_declares_its_question_tool():
    assert QR.question_tools("claude") == {"askuserquestion"}
    assert QR.question_tools("kilo") == QR.question_tools("opencode") == {"question"}
    assert "request_user_input" in QR.question_tools("codex")
    assert QR.question_tools("") == frozenset() and QR.question_tools("aider") == frozenset()
    for h in ("claude", "kilo", "opencode", "codex"):  # a routed tool is also one the guard sees
        hk = harnessreg.get(h).hooks
        assert set(hk.question_tools) <= set(hk.lane_denied_tools)


def test_extract_reads_the_common_shapes():
    text, options, rec = QR.extract(CLAUDE["tool_input"])
    assert (options, rec) == (["sqlite", "postgres"], "sqlite")
    assert (
        text == "Which store? Options: sqlite (Recommended) (x); postgres (y)."
    )  # descriptions kept
    assert QR.extract(KILO["args"]) == ("Which store?", ["sqlite", "postgres"], "")
    assert QR.extract({"question": "free?"}) == ("free?", [], "")
    two = QR.extract({"questions": [{"question": "a"}, {"question": "b", "options": ["x", "y"]}]})
    assert two == ("(1) a (2) b Options: x; y.", [], "")
    five = {"questions": [{"question": "Which?", "options": list("abcde")}]}
    assert QR.extract(five) == ("Which? Options: a; b; c; d; e.", [], "")  # not 2-4: free text
    one = {"questions": [{"question": "Which?", "options": ["only"]}]}
    assert QR.extract(one) == ("Which? Options: only.", [], "")  # one option is no choice
    multi = {"questions": [{"question": "Which?", "multiSelect": True, "options": ["a", "b"]}]}
    # multi-select cannot be a single choice: free text that lists every option
    assert QR.extract(multi) == ("Which? Options (any number): a; b.", [], "")
    assert QR.extract({}) is None and QR.extract("x") is None


@pytest.mark.parametrize("harness", sorted(FAKES))
def test_the_lane_hook_files_the_question_and_refuses_the_call(repo, harness, monkeypatch, capsys):
    (repo / ".ddflow").mkdir(exist_ok=True)
    payload = FAKES[harness]
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({**payload, "cwd": str(repo)})))
    code = LC.main(["--repo", str(repo), "--agent", "lane-a", f"--harness={harness}"])
    err = capsys.readouterr().err
    assert code == LC.REFUSE
    rows = [r for r in _asks(repo).values() if r["type"] == Q.QUESTION]
    assert len(rows) == 1 and rows[0]["requested_by"] == "lane-a"
    assert rows[0]["id"] in err and f"ddflow wait --approval {rows[0]['id']}" in err
    assert Q.record_of(rows[0])["text"].startswith("Which store?")
    # the same call again is the same question
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({**payload, "cwd": str(repo)})))
    assert LC.main(["--repo", str(repo), "--agent", "lane-a", f"--harness={harness}"]) == LC.REFUSE
    assert len([r for r in _asks(repo).values() if r["type"] == Q.QUESTION]) == 1


def test_a_harness_without_question_tools_keeps_the_plain_refusal(repo):
    (repo / ".ddflow").mkdir(exist_ok=True)
    code, msg = LC.denied_tool_verdict(
        {"tool_name": "schedule_wakeup"}, "kilo", repo=repo, agent="lane-a"
    )
    assert code == LC.REFUSE and "ddflow approvals question" in msg
    assert not _asks(repo)


def test_the_claude_recommended_label_becomes_the_recommendation(repo):
    (repo / ".ddflow").mkdir(exist_ok=True)
    LC.denied_tool_verdict(CLAUDE, "claude", repo=repo, agent="lane-a")
    (row,) = _asks(repo).values()
    assert Q.record_of(row)["recommend"] == "sqlite" and row["options"] == ["sqlite", "postgres"]


def _file(repo: Path, **kw):
    log = EventLog(repo, "lane-a")
    return Q.file(log, Config.load(repo), agent="lane-a", text="Which?", now=1.0e9 + 0, **kw)


def test_recommend_and_why_are_checked(repo):
    (repo / ".ddflow").mkdir(exist_ok=True)
    with pytest.raises(Q.AskRefused, match="none of the options"):
        _file(repo, options=["a", "b"], recommend="c", why="w")
    with pytest.raises(Q.AskRefused, match="recommended one too"):
        _file(repo, options=["a", "b"], why="because")


@pytest.mark.parametrize("key", ["retry-key", ""])
def test_whitespace_only_why_is_the_same_as_no_why_on_a_retry(repo, key):
    (repo / ".ddflow").mkdir(exist_ok=True)
    first = _file(repo, options=["a", "b"], key=key, recommend="a", why=" \t\n")
    retry = _file(repo, options=["a", "b"], key=key, recommend="a")
    assert retry.id == first.id and not retry.new
    (row,) = _asks(repo).values()
    assert "why" not in Q.record_of(row)


def test_a_question_without_a_recommendation_keeps_its_old_record(repo):
    (repo / ".ddflow").mkdir(exist_ok=True)
    f = _file(repo, options=["a", "b"])
    (row,) = _asks(repo).values()
    assert "recommend" not in Q.record_of(row) and Q.recommendation(row) == "" and f.new


def test_cli_files_and_renders_the_recommendation(repo):
    run_cli(repo, "init")
    code, out, err = run_cli(
        repo, "approvals", "question", "Which store?", "--option", "sqlite", "--option", "pg",
        "--recommend", "sqlite", "--why", "it needs no server", "--key", "k1",
    )  # fmt: skip
    assert code == 0, out + err
    qid = next(w for w in out.split() if w.startswith("Q"))
    _c, shown, _e = run_cli(repo, "approvals", "show", qid)
    assert "recommended" in shown and "sqlite, because it needs no server" in shown
    _c, pend, _e = run_cli(repo, "approvals", "pending")
    assert "sqlite, because it needs no server" in pend
    _c, log, _e = run_cli(repo, "approvals", "log")
    assert qid in log and '"sqlite", because "it needs no server"' in log
    out = AH.approvals_ask(repo, qid)
    body = json.dumps(out.data["input"])
    assert "recommended by the asker: it needs no server" in body
    assert out.data["input"]["questions"][0]["question"].startswith("Agent ")


def test_cli_refuses_a_recommendation_that_is_no_option(repo):
    run_cli(repo, "init")
    code, out, err = run_cli(
        repo,
        "approvals",
        "question",
        "Which?",
        "--option",
        "a",
        "--option",
        "b",
        "--recommend",
        "z",
    )
    assert code != 0 and "none of the options" in out + err


def test_the_mcp_ask_has_no_new_parameter_and_still_carries_a_recommendation(repo):
    """The session-start ceiling leaves no room for MCP `recommend`/`why`: the face reuses
    `reason` as the why and "(Recommended)" on an option as the recommendation."""
    from ddflow.surfaces import mcp
    from ddflow.surfaces.declared import approvals as D

    run_cli(repo, "init")
    assert not {"recommend", "why"} & {p.name for c in D._MCP for p in c.params}
    out = D._question(
        repo,
        {
            "text": "Which?",
            "options": ["a (Recommended)", "b"],
            "reason": "it is smaller",
        },
        "lane-a",
    )
    assert out.exit == 0
    (row,) = [r for r in _asks(repo).values() if r["type"] == Q.QUESTION]
    assert row["options"] == ["a", "b"] and Q.recommendation(row) == (
        'lane-a: "a", because "it is smaller"'
    )
    got = mcp.Server(repo, called_from=repo).handle(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    )
    assert "tools" in got["result"]


def test_a_routed_question_is_about_the_item_the_lane_holds(repo):
    """A lane that ends with its routed question open must be found by the supervisor, which looks
    for questions about the lane's item (`waiting_on`)."""
    import time

    run_cli(repo, "init")
    EventLog(repo, "lead").append("task.added", "ONE", {"title": "ONE", "kind": "task"})
    code, _o, err = run_cli(repo, "claim", "ONE", "--agent", "lane-a", "--no-worktree")
    assert code == 0, err
    LC.denied_tool_verdict(CLAUDE, "claude", repo=repo, agent="lane-a")
    (row,) = [r for r in _asks(repo).values() if r["type"] == Q.QUESTION]
    assert Q.record_of(row)["item"] == "ONE"
    state = fold(EventLog(repo, "x").read_all(), strict=False)
    assert Q.waiting_on(state, "lane-a", "ONE", time.time()) == [row["id"]]


def test_a_repeat_after_the_answer_was_handed_over_points_at_show(repo):
    from ddflow.api import approvals_answer as AA
    from ddflow.api import lifecycle as L

    run_cli(repo, "init")
    LC.denied_tool_verdict(CLAUDE, "claude", repo=repo, agent="lane-a")
    (row,) = [r for r in _asks(repo).values() if r["type"] == Q.QUESTION]
    AA.approvals_answer(repo, row["id"], text="sqlite")
    got = L.wait(repo, approval=row["id"], agent="lane-a", timeout_s=0, poll_s=0.05)
    assert got.exit == 0
    code, msg = LC.denied_tool_verdict(CLAUDE, "claude", repo=repo, agent="lane-a")
    assert code == LC.REFUSE and f"ddflow approvals show {row['id']}" in msg
    assert "ddflow wait --approval" not in msg


def test_an_mcp_reason_without_a_recommendation_is_refused_not_dropped(repo):
    from ddflow.api.approvals_question import approvals_question

    run_cli(repo, "init")
    out = approvals_question(
        repo, "Which?", options=["a", "b"], reason="b is safer", agent="lane-a"
    )
    assert out.exit != 0 and "recommended one too" in out.reason
    assert not _asks(repo)


def test_the_log_filters_questions_by_their_verb(repo):
    run_cli(repo, "init")
    LC.denied_tool_verdict(CLAUDE, "claude", repo=repo, agent="lane-a")
    code, log, err = run_cli(repo, "approvals", "log", "--verb", "question")
    assert code == 0 and "question" in log and "lane-a" in log, log + err
    code, log, err = run_cli(repo, "approvals", "log", "--verb", "complete")
    assert "lane-a" not in log


def test_a_recommended_label_keeps_both_choices_of_a_two_option_call():
    got = QR.extract(
        {"questions": [{"question": "Ship?", "options": ["hold", "ship (recommended)"]}]}
    )
    assert got == ("Ship?", ["hold", "ship"], "ship")


def test_a_changed_recommendation_is_a_new_question_not_a_key_clash(repo):
    run_cli(repo, "init")
    plain = {"questions": [{"question": "Which?", "options": ["a", "b"]}]}
    marked = {"questions": [{"question": "Which?", "options": ["a (Recommended)", "b"]}]}
    for args in (plain, plain, marked):
        code, msg = LC.denied_tool_verdict(
            {"tool_name": "AskUserQuestion", "tool_input": args},
            "claude",
            repo=repo,
            agent="lane-a",
        )
        assert code == LC.REFUSE and "was not filed" not in msg, msg
    assert len([r for r in _asks(repo).values() if r["type"] == Q.QUESTION]) == 2
