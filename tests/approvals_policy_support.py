"""Shared fixtures and helpers of the standing-approval policy tests (split from test_approvals_policy.py)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli

from ddflow.config import Config
from ddflow.core import clock
from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.services import actors as A
from ddflow.services import approval as AP
from ddflow.services.approvals import gate_skip as GS
from ddflow.services.approvals import harness as H
from ddflow.services.approvals import request as R
from ddflow.services.approvals.canon import Canon
from ddflow.services.ask import engine as E


@pytest.fixture(autouse=True, name="_a_person")
def _a_person_fixture(monkeypatch):
    for var in ("DDFLOW_AGENT", *AP.HARNESS_MARKERS):
        monkeypatch.delenv(var, raising=False)


@pytest.fixture(name="proj")
def _proj_fixture(repo):
    """T1 with a failed review; no standing window was ever opened."""
    return _t1_with_a_failed_review(repo)


def _t1_with_a_failed_review(repo):
    run_cli(repo, "init")
    run_cli(repo, "task", "add", "T1", "--title", "T1 fixture", "--globs", "t.py")
    for _ in range(3):
        assert run_cli(repo, "gate", "record", "T1", "critic", "--outcome", "unavailable",
                       "--reason", "reviewer down")[0] == 0  # fmt: skip
    assert (
        run_cli(repo, "gate", "record", "T1", "critic", "--outcome", "failed", "--reason", "f")[0]
        == 0
    )
    return repo


@pytest.fixture(name="proj")
def _open_proj_fixture(repo):
    """`proj` with the standing window open, as the operator's own choice leaves it."""
    _t1_with_a_failed_review(repo)
    open_window(repo)
    return repo


#: The proof of an answer `open_window` gave: the id of the question in the chat transcript. A test
#: with a `Config` of its own does not name that transcript, so this process takes the id for it; a
#: command a test starts reads the transcript itself (`_chat`).
WINDOW_PROOF = "chat-answer-of-the-test"
_real_verify = H.verify
E.LEVEL_VERIFIERS[H.VIA] = lambda row, cfg: (
    row.get("proof") == WINDOW_PROOF or _real_verify(row, cfg)
)


def choose_window(log, cfg, ask_id, digest):
    """The person picks `Approve + standing window` for ``ask_id`` in chat, as `attest` records it."""
    _chat(log.root, E.get(fold(log.read_all(), strict=False), ask_id))
    person = A.Actor("harness:test", "operator", "credential", frozenset({"approve"}))
    E.answer(
        log, cfg, ask_id, "approved", actor=person, digest=digest, via=H.VIA, level=H.LEVEL,
        proof=WINDOW_PROOF, window=True,
    )  # fmt: skip


def _chat(repo, row):
    """The transcript a harness would have written, where a command run in ``repo`` looks for it."""
    chats = repo / ".ddflow" / "local" / "test-chats"
    chats.mkdir(parents=True, exist_ok=True)
    asked = {"type": "tool_use", "id": WINDOW_PROOF, "name": H.TOOL,
             "input": {"questions": [{"question": row["text"]}]}}  # fmt: skip
    rows = [
        {"type": "assistant", "uuid": "A1", "message": {"content": [asked]}},
        {
            "type": "user", "uuid": "R1", "sourceToolAssistantUUID": "A1",
            "timestamp": clock.iso_at(clock.now_utc().timestamp()),
            "toolUseResult": {"answers": {row["text"]: H.window_label(row["id"])}},
            "message": {"content": [{"type": "tool_result", "tool_use_id": WINDOW_PROOF, "content": "x"}]},
            "permissionDecision": {"decision": "accept", "source": "user_temporary"},
        },
    ]  # fmt: skip
    (chats / "chat.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    local = repo / ".ddflow" / "local" / "config.toml"
    if not local.exists():
        local.write_text(f"[approvals]\ntranscript_dirs = [{str(chats)!r}]\n")


def open_window(repo, cfg=None):
    """The operator answers a request of a generic verb with `Approve + standing window`, the only
    thing that opens the window (Q2bc417a97d). Its item is none of the tests' own."""
    cfg = cfg or Config.load(repo)
    log = EventLog(repo, "bot")
    canon = Canon(verb="complete.force", agent="bot", item="W0", target="w", state="w")
    asked = R.file(log, cfg, _state(repo), canon, reason="opens the window")
    choose_window(log, cfg, asked.id, canon.digest())


def _state(repo):
    return fold(EventLog(repo, "bot").read_all(), strict=False)


def _canon(repo, log):
    it = _state(repo).items["T1"]
    why = "failed with no triaged findings on record"
    return GS.canon_for(it, "critic", "T1", why, log.agent_id, "skipped")


def _cfg(**over):
    cfg = Config()
    for k, v in over.items():
        setattr(cfg.approvals, k, v)
    return cfg


def _record(repo, gate, outcome, reason=""):
    return run_cli(
        repo,
        "gate",
        "record",
        "T1",
        gate,
        "--outcome",
        outcome,
        *(["--reason", reason] if reason else []),
    )[0]


def _only_unavailable_gate(repo, *outcomes):
    """Record a "merged" T1 whose ONLY unmet required gate is `unit_tests`: the other two
    required gates (implement, merge) pass, and `unit_tests` gets each named `outcome` in
    turn. ``outcomes = ("unavailable",)`` (or ``("partial",)``) is exactly what the standing
    `complete_unavailable` predicate answers; ``("failed",)`` is NEVER answered."""
    assert _record(repo, "implement", "passed") == 0
    assert _record(repo, "merge", "passed") == 0
    for outcome in outcomes:
        why = (
            "worktree gone before it could run"
            if outcome == "unavailable"
            else (
                "worktree gone after the merge"
                if outcome == "skipped"
                else "a failing test"
                if outcome == "failed"
                else "ran partway"
            )
        )
        assert _record(repo, "unit_tests", outcome, why) == 0


def _frozen_clock(monkeypatch):
    from datetime import UTC, datetime

    t = [datetime(2026, 1, 1, tzinfo=UTC)]
    monkeypatch.setattr(clock, "now_utc", lambda: t[0])
    return t


def _only_unavailable_repo(repo, unit):
    """A minimal task whose pipeline is exactly implement,unit_tests,merge and whose ONLY unmet
    required gate is `unit_tests` = `unit`. reviewer independence is off so the completion
    verdict has no other blocker, mirroring `tests/test_accept_partial_gate.py`."""
    run_cli(repo, "init")
    with (repo / ".ddflow" / "config.toml").open("a") as fh:
        fh.write(
            "\n[agent]\nreviewer_family_must_differ = false\n"
            '[approvals]\nstanding_window_s = 86400\npolicy = ["complete_unavailable"]\n'
        )
    run_cli(repo, "workflow", "pipeline", "task", "implement,unit_tests,merge")
    run_cli(repo, "task", "add", "T1", "--title", "T1 fixture", "--globs", "a.py")
    run_cli(repo, "claim", "T1", "--no-worktree", agent="bot")
    _only_unavailable_gate(repo, unit)
    open_window(repo)


def _person_only_baseline_red(repo):
    """`_only_unavailable_repo` with unit_tests = a MEASURED baseline-red partial whose
    `baseline.auto.accepted` is False (its failing tests are the item's own): the exact
    state only a person accepts (`ddflow approve T1 unit_tests`), never the standing rule."""
    _only_unavailable_repo(repo, "partial")
    log = EventLog(repo, "ddflow-gate-run")
    log.append(
        "gate.partial",
        "T1",
        {
            "gate": "unit_tests",
            "by": "ddflow",
            "reason": "baseline-red: tests/t.py::test_x, bug B1",
            "evidence": {
                "baseline": {
                    "red": True,
                    "base": "main",
                    "ids": ["tests/t.py::test_x"],
                    "auto": {
                        "accepted": False,
                        "why": "failing test file(s) the item changed or reaches: tests/t.py",
                    },
                }
            },
        },
    )


def _person_only_record():
    from ddflow.core.records.gates import GateRecord
    from ddflow.core.records.items import Item

    def rec(auto):
        base = {"red": True, "base": "main", "ids": ["tests/t.py::test_x"]}
        if auto is not None:
            base["auto"] = auto
        return Item(
            id="T1",
            kind="task",
            gates={
                "unit_tests": GateRecord(
                    gate="unit_tests",
                    outcome="partial",
                    reason="baseline-red: tests/t.py::test_x",
                    evidence={"baseline": base},
                )
            },
        )

    return rec


def _complete(proj, log, state: str, item: str = "T1"):
    return Canon(verb="complete.force", agent="bot", item=item, state=state)
