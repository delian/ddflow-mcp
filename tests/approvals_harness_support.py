"""Shared fabricated transcripts and asks for the approval harness test modules."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from ddflow.config import Config
from ddflow.core.handlers.asks import asks_of
from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.services import approval as AP
from ddflow.services.approvals import harness as H
from ddflow.services.approvals import request as R
from ddflow.services.approvals.canon import Canon
from ddflow.services.ask import engine as E

VERB = "gate.skip.failed_review"


@pytest.fixture(autouse=True)
def _a_person(monkeypatch, tmp_path):
    for var in ("DDFLOW_AGENT", "DDFLOW_APPROVALS_FORBID_CHAT_FOR_T3", *AP.HARNESS_MARKERS):
        monkeypatch.delenv(var, raising=False)
    # Descriptor paths resolve below an isolated HOME; configured stores stay in tmp_path too.
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    # Never shadow the lazy descriptor lookup with the module's removed legacy constant.
    H.__dict__.pop("KILO_DB", None)


@pytest.fixture
def log(repo):
    return EventLog(repo, "bot")


def _test_cfg(tmp_path):
    """An explicit pytest root shared by the SQLite and transcript fixtures."""
    c = Config()
    c._test_root = tmp_path
    c.approvals.transcript_dirs = [str(tmp_path / "projects")]
    return c


@pytest.fixture
def cfg(tmp_path):
    return _test_cfg(tmp_path)


def _state(log):
    return fold(log.read_all(), strict=False)


def _canon(**over):
    base = {"verb": VERB, "agent": "bot", "item": "T1", "target": "critic", "state": "s1"}
    base.update(over)
    return Canon(**base)


def _file(log, cfg, canon=None):
    filed = R.file(log, cfg, _state(log), canon or _canon(), reason="r")
    return asks_of(_state(log))[filed.id]


def _question(log, cfg, *, text="pick red or blue?", options=()):
    """A question ask: free text, or multiple-choice when ``options`` is set."""
    qid = E.request(
        log,
        cfg,
        subject="a question",
        text=text,
        kind=E.QUESTION,
        options=options,
    ).id
    return asks_of(_state(log))[qid]


def _transcript(cfg, name, rows):
    d = Path(cfg.approvals.transcript_dirs[0]) / "slug"
    d.mkdir(parents=True, exist_ok=True)
    path = d / f"{name}.jsonl"
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    return path


def _asked(question, uid="A1", tool_id="U1"):
    return {
        "type": "assistant", "uuid": uid,
        "message": {"content": [{"type": "tool_use", "id": tool_id, "name": H.TOOL,
                                 "input": {"questions": [{"question": question}]}}]},
    }  # fmt: skip


def _answered(question, answer, uid="A1", tool_id="U1", decision="accept"):
    row = {
        "type": "user", "uuid": "R1", "sourceToolAssistantUUID": uid, "timestamp": "2026-10-23T10:00:00Z",
        "toolUseResult": {"answers": {question: answer}},
        "message": {"content": [{"type": "tool_result", "tool_use_id": tool_id, "content": "x"}]},
    }  # fmt: skip
    if decision:
        row["permissionDecision"] = {"decision": decision, "source": "user_temporary"}
    return row


def _approved_row(row):
    ask_id = row["id"]
    uid, tool_id = f"A1-{ask_id}", f"U1-{ask_id}"
    yes, _no = H.labels(ask_id)
    return [_asked(row["text"], uid, tool_id), _answered(row["text"], yes, uid, tool_id)]


def _native_answer_rows(question, answer, alternative, tool, call_id):
    question_id = json.dumps([tool, call_id, 0])
    reply_text = (
        "<send_user_message_question_reply>\n"
        + json.dumps([{"answer": answer, "question": question, "questionItemId": question_id}])
        + "\n</send_user_message_question_reply>"
    )
    call = {
        "type": "function_call",
        "name": tool,
        "call_id": call_id,
        "arguments": json.dumps(
            {"questions": [{"title": question, "options": [answer, alternative]}]}
        ),
    }
    accepted = {"type": "function_call_output", "call_id": call_id, "output": '{"accepted":true}'}
    answer_row = {
        "type": "message",
        "role": "user",
        "content": [{"type": "input_text", "text": reply_text}],
        "internal_chat_message_metadata_passthrough": {
            "content_item_kinds": ["user.text"],
            "content_item_metadata": [{"provenance": {"type": "user"}}],
        },
    }
    return [
        {"type": "response_item", "payload": payload} for payload in (call, accepted, answer_row)
    ]


def _state_row(log, ask_id):
    return H.E.get(fold(log.read_all(), strict=False), ask_id)


def _kilo_tool():
    descriptor = H.harnessreg.get("kilo")
    assert descriptor is not None and descriptor.transcripts is not None
    return descriptor.transcripts.question_tool


def _kilo_question(question, answer, *, status="completed", pid="prt_1"):
    """One Kilo question tool part: the harness-written record."""
    state = {
        "status": status,
        "input": {"questions": [{"question": question}]},
    }
    if answer is not None:
        state["metadata"] = {"answers": [[answer]], "truncated": False}
    return {
        "id": pid,
        "data": {"type": "tool", "tool": _kilo_tool(), "callID": "call_1", "state": state},
    }


def _kilo_text(text, pid="prt_txt"):
    """A Kilo text part: what the agent wrote, never an answer."""
    return {"id": pid, "data": {"type": "text", "text": text}}


def _kilo_db(cfg, parts, path=None, *, basetemp=None):
    """A minimal part table explicitly bounded by a pytest/test root.

    ``basetemp`` accepts pytest's actual temporary root, including custom --basetemp.
    ``cfg.root`` alone is not a sandbox declaration. Every target stays below the explicit root.
    """
    import time as _time

    path = Path(path or cfg.approvals.transcript_dirs[0])
    explicit_root = Path(basetemp) if basetemp is not None else getattr(cfg, "_test_root", None)
    if explicit_root is None:
        raise AssertionError(
            "fixture needs an explicit test root (basetemp=tmp_path or cfg._test_root), "
            "never an ambient directory from the operator's transcript/database configuration"
        )
    root = Path(explicit_root)
    if not path.resolve().is_relative_to(root.resolve()):
        raise AssertionError(
            "fixture store must be an isolated temporary path below pytest/test root, "
            f"never the operator's database: {path}"
        )
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path)
    con.execute(
        "CREATE TABLE IF NOT EXISTS part (id TEXT PRIMARY KEY, session_id TEXT NOT NULL, "
        "time_created INTEGER NOT NULL, data TEXT NOT NULL)"
    )
    for i, part in enumerate(parts):
        con.execute(
            "INSERT INTO part (id, session_id, time_created, data) VALUES (?, ?, ?, ?)",
            (part["id"], "ses_test", int(_time.time() * 1000) + i, json.dumps(part["data"])),
        )
    con.commit()
    con.close()
    return path


def _kilo_cfg(cfg):
    """A config whose harness transcript store is a Kilo SQLite file, not a JSONL directory."""
    cfg.approvals.transcript_dirs = [str(Path(cfg.approvals.transcript_dirs[0]).parent / "kilo.db")]
    return cfg
