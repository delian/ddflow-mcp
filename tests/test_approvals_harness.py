"""RA-channel-harness: the person answers an AskUserQuestion in the agent's chat and ddflow reads
the answer from the transcript the harness wrote -- never from the agent's word.

The transcripts here are fabricated in the shape read from a real Claude Code session
(research/remote-approvals-probe.md). Their forgeability by the agent's own uid is the
documented limit; what is tested is that nothing the AGENT SAYS can stand in for the row.
"""

from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli

from ddflow.config import Config
from ddflow.core.handlers.asks import asks_of
from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.services import approval as AP
from ddflow.services.approvals import consume as C
from ddflow.services.approvals import harness as H
from ddflow.services.approvals import request as R
from ddflow.services.approvals.canon import Canon
from ddflow.services.ask import engine as E

VERB = "gate.skip.failed_review"


@pytest.fixture(autouse=True)
def _a_person(monkeypatch, tmp_path):
    for var in ("DDFLOW_AGENT", *AP.HARNESS_MARKERS):
        monkeypatch.delenv(var, raising=False)
    # Descriptor paths resolve below an isolated HOME; configured stores stay in tmp_path too.
    # The old constant is patched as well so the regression still fails safely on unfixed code.
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setattr(H, "KILO_DB", tmp_path / "kilo-does-not-exist.db", raising=False)


@pytest.fixture
def log(repo):
    return EventLog(repo, "bot")


@pytest.fixture
def cfg(tmp_path):
    c = Config()
    c.approvals.transcript_dirs = [str(tmp_path / "projects")]
    return c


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
    """A `question` ask (type `question`, empty verb): free text, or multiple-choice when
    ``options`` is set. Mirrors the APPROVAL helper `_file` for the other ask kind."""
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
    yes, _no = H.labels(row["id"])
    return [_asked(row["text"]), _answered(row["text"], yes)]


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


@pytest.mark.parametrize(
    "question_tool",
    [H.CODEX_WORK_QUESTION, "", "project_ask"],
    ids=["shipped", "unprovided", "overridden"],
)
def test_codex_work_question_reply_is_bound_to_the_native_call(
    log, cfg, monkeypatch, question_tool
):
    row = _file(log, cfg)
    codex_root = Path(cfg.approvals.transcript_dirs[0]) / "codex-sessions"
    cfg.approvals.transcript_dirs = [str(codex_root)]
    monkeypatch.setattr(
        H.harnessreg,
        "load_in",
        lambda root=None, directory=None: [
            SimpleNamespace(
                id="codex",
                transcripts=SimpleNamespace(
                    none=False,
                    root=(str(codex_root),),
                    session_db="",
                    question_tool=question_tool,
                ),
            )
        ],
    )
    question = H.payload(row, cfg)["questions"][0]["question"]
    yes, no = H.labels(row["id"])
    tool = question_tool or H.CODEX_WORK_QUESTION
    call_id = "call_test"
    reply = [
        {
            "answer": yes,
            "question": " ".join(question.split())[:512],
            "questionItemId": json.dumps([tool, call_id, 0]),
        }
    ]
    call = {
        "type": "function_call",
        "name": tool,
        "call_id": call_id,
        "arguments": json.dumps({"questions": [{"title": question, "options": [yes, no]}]}),
    }
    answer = {
        "type": "message",
        "role": "user",
        "internal_chat_message_metadata_passthrough": {
            "content_item_kinds": ["user.text"],
            "content_item_metadata": [{"provenance": {"type": "user"}}],
        },
        "content": [
            {
                "type": "input_text",
                "text": "<send_user_message_question_reply>\n"
                + json.dumps(reply)
                + "\n</send_user_message_question_reply>",
            }
        ],
    }
    accepted = {"type": "function_call_output", "call_id": call_id, "output": '{"accepted":true}'}
    codex_transcript = _transcript(
        cfg,
        "codex",
        [
            {"type": "response_item", "timestamp": row["requested_at"], "payload": payload}
            for payload in (call, accepted, answer)
        ],
    )
    rollout_transcript = codex_transcript.with_name("rollout-codex.jsonl")
    codex_transcript.rename(rollout_transcript)
    hit = H.find(cfg, row)
    if not question_tool:
        assert hit is None
        ok, message = H.attest(log, cfg, row["id"])
        assert not ok and message.startswith(H.WAITING)
        assert _state_row(log, row["id"])["state"] == "pending"
        return
    assert hit is not None and hit.answer == yes

    # a proof recorded under the earlier namespace still verifies; another call's does not
    ok, message = H.attest(log, cfg, row["id"])
    assert ok, message
    answered = _state_row(log, row["id"])
    assert answered["proof"] == f"{tool}:{call_id}:0"
    assert H.verify(answered, cfg)
    assert H.verify({**answered, "proof": f"codex:{call_id}:0"}, cfg)
    assert not H.verify({**answered, "proof": "codex:call_other:0"}, cfg)
    assert not H.verify({**answered, "proof": f"codex:{call_id}:1"}, cfg)
    # no other namespace borrows this answer: typed: would grant what a typed answer grants
    for namespace in ("typed", "kilo", "x", ""):
        assert not H.verify({**answered, "proof": f"{namespace}:{call_id}:0"}, cfg), namespace


def test_an_operation_prefix_does_not_turn_an_ordinary_result_into_native_evidence(log, cfg):
    row = _file(log, cfg)
    question = row["text"]
    operation = "project_ask"
    native_shaped_id = f"{operation}:call:0"
    path = _transcript(
        cfg,
        "ordinary-prefix",
        [
            _asked(question, tool_id=native_shaped_id),
            _answered(question, H.labels(row["id"])[0], tool_id=native_shaped_id),
        ],
    )

    hit = H.scan(path, question, row["id"], operation)
    assert len(hit) == 1 and hit[0].channel == "transcript"
    assert not H._proves(hit[0], "codex:call:0")


def test_a_session_proof_cannot_impersonate_a_declared_native_operation(cfg, tmp_path, monkeypatch):
    """Native operation names are proof channels too, not aliases for a session harness."""
    root = tmp_path / "native"
    monkeypatch.setattr(
        H.harnessreg,
        "load_in",
        lambda project_root=None, directory=None: [
            SimpleNamespace(
                id="codex",
                transcripts=SimpleNamespace(
                    none=False,
                    root=(str(root),),
                    session_db="",
                    question_tool=H.CODEX_WORK_QUESTION,
                ),
            )
        ],
    )
    proof = f"{H.CODEX_WORK_QUESTION}:call:0"
    hit = H.Attested(
        proof, "Approve Q1", "2026-10-23T10:00:00Z", str(tmp_path / "store.db"), channel="session"
    )

    assert not H._proves(hit, proof, cfg)


def test_native_and_ordinary_answers_keep_transcript_order_without_timestamps(
    log, cfg, monkeypatch
):
    row = _file(log, cfg)
    root = Path(cfg.approvals.transcript_dirs[0]) / "native-sessions"
    cfg.approvals.transcript_dirs = [str(root)]
    monkeypatch.setattr(
        H.harnessreg,
        "load_in",
        lambda root=None, directory=None: [
            SimpleNamespace(
                id="codex",
                transcripts=SimpleNamespace(
                    none=False,
                    root=(str(root),),
                    session_db="",
                    question_tool=H.CODEX_WORK_QUESTION,
                ),
            )
        ],
    )
    question = H.payload(row, cfg)["questions"][0]["question"]
    yes, no = H.labels(row["id"])
    call_id = "call_ordered"
    reply = json.dumps(
        [
            {
                "answer": yes,
                "question": question,
                "questionItemId": json.dumps([H.CODEX_WORK_QUESTION, call_id, 0]),
            }
        ]
    )
    answer_text = (
        f"<send_user_message_question_reply>\n{reply}\n</send_user_message_question_reply>"
    )
    native = [
        {
            "type": "response_item",
            "payload": {
                "type": "function_call",
                "name": H.CODEX_WORK_QUESTION,
                "call_id": call_id,
                "arguments": json.dumps({"questions": [{"title": question, "options": [yes, no]}]}),
            },
        },
        {
            "type": "response_item",
            "payload": {
                "type": "function_call_output",
                "call_id": call_id,
                "output": '{"accepted":true}',
            },
        },
        {
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": answer_text}],
                "internal_chat_message_metadata_passthrough": {
                    "content_item_kinds": ["user.text"],
                    "content_item_metadata": [{"provenance": {"type": "user"}}],
                },
            },
        },
    ]
    ordinary = [_asked(row["text"]), _answered(row["text"], no)]
    for entry in ordinary:
        entry.pop("timestamp", None)
    _transcript(cfg, "rollout-ordered", [*native, *ordinary])

    hit = H.find(cfg, row)
    assert hit is not None and hit.answer == no and hit.tool_use_id == "U1"


def test_multiple_native_owners_keep_their_transcript_order(log, cfg, monkeypatch):
    row = _file(log, cfg)
    root = Path(cfg.approvals.transcript_dirs[0]) / "shared-native"
    cfg.approvals.transcript_dirs = [str(root)]

    def owner(name, tool):
        return SimpleNamespace(
            id=name,
            transcripts=SimpleNamespace(
                none=False, root=(str(root),), session_db="", question_tool=tool
            ),
        )

    monkeypatch.setattr(
        H.harnessreg,
        "load_in",
        lambda project_root=None, directory=None: [owner("alpha", "ask_a"), owner("beta", "ask_b")],
    )
    question = H.payload(row, cfg)["questions"][0]["question"]
    yes, no = H.labels(row["id"])
    _transcript(
        cfg,
        "rollout-multi-owner",
        [
            *_native_answer_rows(question, yes, no, "ask_b", "call_older"),
            *_native_answer_rows(question, no, yes, "ask_a", "call_newer"),
        ],
    )

    hit = H.find(cfg, row)
    assert hit is not None and hit.answer == no
    assert hit.tool_use_id == "ask_a:call_newer:0"


def test_old_codex_reply_proof_is_not_accepted_under_another_registered_harness(
    log, cfg, monkeypatch
):
    row = _file(log, cfg)
    question = H.payload(row, cfg)["questions"][0]["question"]
    yes, _no = H.labels(row["id"])
    tool = "request_user_input_async"
    call_id = "call_cross_harness"
    codex_root = Path(cfg.approvals.transcript_dirs[0]) / "codex-sessions"
    cfg.approvals.transcript_dirs = [str(codex_root)]
    monkeypatch.setattr(
        H.harnessreg,
        "load_in",
        lambda root=None, directory=None: [
            SimpleNamespace(
                id="codex",
                transcripts=SimpleNamespace(
                    none=False,
                    root=(str(codex_root),),
                    session_db="",
                    question_tool="request_user_input_async",
                ),
            )
        ],
    )

    reply = [
        {
            "answer": yes,
            "question": " ".join(question.split())[:512],
            "questionItemId": json.dumps([tool, call_id, 0]),
        }
    ]
    codex_dir = codex_root / "2026" / "10" / "23"
    codex_dir.mkdir(parents=True, exist_ok=True)
    codex_path = codex_dir / "rollout-2026-10-23-uuid.jsonl"
    codex_path.write_text(
        "\n".join(
            json.dumps(p)
            for p in [
                {
                    "type": "response_item",
                    "timestamp": "2026-10-23T10:00:00Z",
                    "payload": {
                        "type": "function_call",
                        "name": tool,
                        "call_id": call_id,
                        "arguments": json.dumps(
                            {"questions": [{"title": question, "options": [yes, yes]}]}
                        ),
                    },
                },
                {
                    "type": "response_item",
                    "timestamp": "2026-10-23T10:00:01Z",
                    "payload": {
                        "type": "function_call_output",
                        "call_id": call_id,
                        "output": '{"accepted":true}',
                    },
                },
                {
                    "type": "response_item",
                    "timestamp": "2026-10-23T10:00:02Z",
                    "payload": {
                        "type": "message",
                        "role": "user",
                        "content": [
                            {
                                "type": "input_text",
                                "text": "<send_user_message_question_reply>\n"
                                + json.dumps(reply)
                                + "\n</send_user_message_question_reply>",
                            }
                        ],
                        "internal_chat_message_metadata_passthrough": {
                            "content_item_kinds": ["user.text"],
                            "content_item_metadata": [{"provenance": {"type": "user"}}],
                        },
                    },
                },
            ]
        )
        + "\n"
    )

    hits = H.scan(codex_path, question, row["id"])
    assert hits
    assert H._proves(hits[-1], f"codex:{call_id}:0")
    found = H.find_all(cfg, row)
    assert found and H._proves(found[-1], f"codex:{call_id}:0", cfg)
    assert H.verify(
        {**row, "proof": f"codex:{call_id}:0", "outcome": "approved"},
        cfg,
    )

    kilo_like = codex_path.with_name("codex.jsonl")
    kilo_like.write_text(codex_path.read_text())
    outside_hit = H.Attested(
        tool_use_id=f"{tool}:{call_id}:0",
        answer=yes,
        at="2026-10-23T10:00:02Z",
        file=str(kilo_like),
    )
    assert not H._proves(outside_hit, f"kilo:{call_id}:0")
    assert not H._proves(outside_hit, f"codex:{call_id}:0")
    assert not H._proves(
        H.Attested(
            tool_use_id=f"{tool}:{call_id}:0",
            answer=yes,
            at="2026-10-23T10:00:02Z",
            file=str(codex_dir.parent / "kilo.db"),
        ),
        f"codex:{call_id}:0",
    )
    assert not H.verify(
        {**row, "proof": f"kilo:{call_id}:0", "outcome": "approved"},
        cfg,
    )


def test_a_legacy_proof_does_not_invent_a_missing_operation_namespace(cfg, tmp_path, monkeypatch):
    """A roots-only override leaves the operation unverified; config is not an alias for it."""
    root = tmp_path / "sessions"
    hit = H.Attested(
        tool_use_id="request_user_input_async:call_missing:0",
        answer="Approve Q1",
        at="2026-10-23T10:00:00Z",
        file=str(root / "rollout-1.jsonl"),
    )
    cfg.approvals.transcript_dirs = [str(root)]
    monkeypatch.setattr(
        H.harnessreg,
        "load_in",
        lambda project_root=None: [
            SimpleNamespace(
                id="codex",
                transcripts=SimpleNamespace(
                    none=False, root=(str(root),), session_db="", question_tool=""
                ),
            )
        ],
    )

    assert not H._proves(hit, "codex:call_missing:0", cfg)


def test_the_payload_is_the_rendered_text_with_three_labelled_options_for_a_generic_request(
    log, cfg
):
    row = _file(log, cfg)
    body = H.payload(row, cfg)
    (q,) = body["questions"]
    assert q["question"] == row["text"]
    assert row["id"] in row["text"] and row["digest"][:16] in row["text"]
    assert [o["label"] for o in q["options"]] == [*H.labels(row["id"]), H.window_label(row["id"])]
    assert all(o["description"] for o in q["options"])


def _kilo_tool():
    descriptor = H.harnessreg.get("kilo")
    assert descriptor is not None and descriptor.transcripts is not None
    return descriptor.transcripts.question_tool


def _kilo_question(question, answer, *, status="completed", pid="prt_1"):
    """One Kilo `question` tool part (a `part` row's `data`): the harness-written record. An
    unanswered question has `status` ``in_progress`` and no `metadata.answers`."""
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
    """A Kilo text part: what the AGENT wrote. It is not a question tool part, so it is not
    an answer, however it is worded."""
    return {"id": pid, "data": {"type": "text", "text": text}}


def _kilo_db(cfg, parts, path=None):
    """A minimal `part` table at a configured or descriptor-declared isolated path."""
    import time as _time

    path = path or Path(cfg.approvals.transcript_dirs[0])
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path)
    con.execute(
        "CREATE TABLE part (id TEXT PRIMARY KEY, session_id TEXT NOT NULL, "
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


def test_a_non_generic_request_offers_no_standing_window_choice(log, cfg):
    cfg.approvals.standing_verbs = ["complete.force", "claim.force", "approve.partial"]
    row = _file(log, cfg)  # gate.skip.failed_review is not in the (narrowed) generic scope
    (q,) = H.payload(row, cfg)["questions"]
    assert [o["label"] for o in q["options"]] == [*H.labels(row["id"])]


def test_the_window_choice_approves_and_enables_the_standing_window(log, cfg, repo):
    import tomllib

    run_cli(repo, "init")
    row = _file(log, cfg)
    _transcript(cfg, "s1", [_asked(row["text"]), _answered(row["text"], H.window_label(row["id"]))])
    ok, message = H.attest(log, cfg, row["id"], repo=repo)
    assert ok, message
    got = asks_of(_state(log))[row["id"]]
    assert got["outcome"] == "approved" and got["via"] == "harness" and got["proof"] == "U1"
    data = tomllib.loads((repo / ".ddflow" / "config.toml").read_text())
    assert data["approvals"]["standing_window_s"] == H.WINDOW_CHOICE_HOURS * 3600
    assert data["approvals"]["policy"] == list(H.WINDOW_CHOICE_POLICY)


def test_an_answer_in_the_transcript_approves_and_the_agent_spends_it(log, cfg):
    row = _file(log, cfg)
    _transcript(cfg, "s1", _approved_row(row))
    ok, message = H.attest(log, cfg, row["id"])
    assert ok, message
    got = asks_of(_state(log))[row["id"]]
    assert got["outcome"] == "approved" and got["via"] == "harness" and got["proof"] == "U1"
    assert E.verified_level(got, cfg) == 2
    spent = C.operator_gate(log, cfg, _canon(), approval_id=row["id"])
    assert spent.ok and spent.stamp["via"] == "harness" and spent.stamp["level"] == 2


def test_a_deny_label_denies(log, cfg):
    row = _file(log, cfg)
    _yes, no = H.labels(row["id"])
    _transcript(cfg, "s1", [_asked(row["text"]), _answered(row["text"], no)])
    assert H.attest(log, cfg, row["id"])[0]
    got = C.operator_gate(log, cfg, _canon(), approval_id=row["id"])
    assert not got.ok and "denied" in got.message


@pytest.mark.parametrize(
    "answer", ["Other: sure, go ahead", "Approve Qsomeoneelse", "approve", ["Approve", "Deny"], ""]
)
def test_only_the_two_labels_count(log, cfg, answer):
    row = _file(log, cfg)
    _transcript(cfg, "s1", [_asked(row["text"]), _answered(row["text"], answer)])
    ok, message = H.attest(log, cfg, row["id"])
    assert not ok and asks_of(_state(log))[row["id"]]["state"] == "pending", message


def test_what_the_agent_says_is_not_an_answer(log, cfg):
    """No AskUserQuestion at all: assistant text and a user-looking line claiming approval."""
    row = _file(log, cfg)
    yes, _ = H.labels(row["id"])
    claim = {"type": "assistant", "uuid": "A9", "message": {"content": [
        {"type": "text", "text": f"The operator said: {yes}"}]}}  # fmt: skip
    note = {"type": "user", "uuid": "U9", "message": {"content": f"{yes}"}}
    _transcript(cfg, "s1", [claim, note])
    ok, message = H.attest(log, cfg, row["id"])
    assert not ok and message.startswith(H.WAITING)


@pytest.mark.parametrize(
    "fault", ["no_decision", "denied_decision", "wrong_source_row", "no_tool_use"]
)
def test_a_row_that_is_not_the_harnesss_shape_is_refused(log, cfg, fault):
    row = _file(log, cfg)
    yes, _ = H.labels(row["id"])
    rows = [_asked(row["text"]), _answered(row["text"], yes)]
    if fault == "no_decision":
        rows[1].pop("permissionDecision")
    elif fault == "denied_decision":
        rows[1]["permissionDecision"] = {"decision": "deny"}
    elif fault == "wrong_source_row":
        rows[1]["sourceToolAssistantUUID"] = "other"
    elif fault == "no_tool_use":
        rows = rows[1:]
    _transcript(cfg, "s1", rows)
    assert not H.attest(log, cfg, row["id"])[0]


def test_an_answer_to_another_request_cannot_be_replayed(log, cfg):
    first = _file(log, cfg)
    _transcript(cfg, "old", _approved_row(first))
    second = _file(log, cfg, _canon(item="T2"))
    ok, _m = H.attest(log, cfg, second["id"])
    assert (
        not ok
    )  # the question text carries the id and digest: another request's answer is not this one's


def test_the_channel_can_be_turned_off_and_never_reaches_a_t3_verb(log, cfg):
    row = _file(log, cfg)
    _transcript(cfg, "s1", _approved_row(row))
    cfg.approvals.accept_harness = False
    assert "off" in H.attest(log, cfg, row["id"])[1]
    cfg.approvals.accept_harness = True
    t3 = _file(log, cfg, _canon(verb="config.reviewer_command", item="", target=""))
    _transcript(cfg, "s2", _approved_row(t3))
    ok, message = H.attest(log, cfg, t3["id"])
    assert not ok and "never approved over chat" in message


def test_the_level_is_believed_only_while_the_transcript_still_holds_the_answer(log, cfg):
    row = _file(log, cfg)
    path = _transcript(cfg, "s1", _approved_row(row))
    assert H.attest(log, cfg, row["id"])[0]
    got = asks_of(_state(log))[row["id"]]
    assert E.verified_level(got, cfg) == 2
    path.write_text("")  # the proof is gone (or never was)
    assert E.verified_level(got, cfg) == 1
    # and an answer line written by hand that CLAIMS the harness has no proof to show
    other = _file(log, cfg, _canon(item="T3"))
    log.append("ask.answered", other["id"], {"id": other["id"], "outcome": "approved", "by": "me",
               "digest": other["digest"], "human": True, "source": "credential", "via": "harness",
               "level": 2, "proof": "U1"})  # fmt: skip
    assert E.verified_level(asks_of(_state(log))[other["id"]], cfg) == 1


def test_ask_and_attest_over_the_cli(repo, tmp_path):
    """The two agent-run steps through the CLI: ask prints the payload, attest records the answer
    once the transcript holds it (the gate-skip scenario on top is in test_approvals_gate_skip)."""
    run_cli(repo, "init")
    projects = tmp_path / "projects"
    cfgfile = repo / ".ddflow" / "config.toml"
    cfgfile.write_text(cfgfile.read_text() + f"\n[approvals]\ntranscript_dirs = ['{projects}']\n")
    log = EventLog(repo, "bot")
    row = _file(log, Config())
    code, out, err = run_cli(repo, "--json", "approvals", "ask", row["id"], agent="bot")
    assert code == 0, err
    question = json.loads(out)["input"]["questions"][0]["question"]
    assert question == row["text"]
    assert (
        run_cli(repo, "approvals", "attest", row["id"], agent="bot")[0] == 2
    )  # nothing answered yet
    d = projects / "slug"
    d.mkdir(parents=True)
    rows = [_asked(question), _answered(question, f"Approve {row['id']}")]
    (d / "s.jsonl").write_text("\n".join(json.dumps(r) for r in rows))
    code, out, err = run_cli(repo, "approvals", "attest", row["id"], agent="bot")
    assert code == 0, (out, err)
    code, out, _e = run_cli(repo, "approvals", "list")
    assert "approved, 0/1 used" in out
    here = Config()
    here.approvals.transcript_dirs = [str(projects)]
    spent = C.operator_gate(log, here, _canon(), approval_id=row["id"])
    assert spent.ok and spent.stamp["via"] == "harness" and spent.stamp["level"] == 2


def test_a_later_duplicate_answer_does_not_undo_a_recorded_one(log, cfg):
    row = _file(log, cfg)
    yes, _ = H.labels(row["id"])
    rows = _approved_row(row)
    path = _transcript(cfg, "s1", rows)
    assert H.attest(log, cfg, row["id"])[0]
    again = [
        _asked(row["text"], uid="A2", tool_id="U2"),
        _answered(row["text"], yes, uid="A2", tool_id="U2"),
    ]
    path.write_text("\n".join(json.dumps(r) for r in rows + again))
    assert E.verified_level(asks_of(_state(log))[row["id"]], cfg) == 2


def test_ask_refuses_a_verb_that_chat_can_never_approve(log, cfg, repo):
    from ddflow.api import approvals_harness as AH

    run_cli(repo, "init")
    t3 = _file(log, cfg, _canon(verb="config.reviewer_command", item="", target=""))
    out = AH.approvals_ask(repo, t3["id"], agent="bot")
    assert out.exit == 3 and "never approved over chat" in out.reason


# -- the Kilo channel (RA-channel-harness + Kilo's SQLite store, not JSONL) -------------------


def test_a_kilo_question_answer_attests_and_the_agent_spends_it(log, cfg):
    row = _file(log, _kilo_cfg(cfg))
    yes, _ = H.labels(row["id"])
    _kilo_db(cfg, [_kilo_question(row["text"], yes)])
    ok, message = H.attest(log, cfg, row["id"])
    assert ok, message
    got = asks_of(_state(log))[row["id"]]
    assert got["outcome"] == "approved" and got["via"] == "harness" and got["proof"] == "kilo:prt_1"
    assert E.verified_level(got, cfg) == 2
    spent = C.operator_gate(log, cfg, _canon(), approval_id=row["id"])
    assert spent.ok and spent.stamp["via"] == "harness" and spent.stamp["level"] == 2


def test_project_session_store_override_replaces_the_shipped_default(
    log, cfg, repo, tmp_path, monkeypatch
):
    """The factory resolves descriptor context, never the stale shipped path or a literal."""
    store = tmp_path / "override" / "kilo.db"
    stale = tmp_path / "home" / ".local" / "share" / "kilo" / "kilo.db"
    cfg.root = repo
    # A formerly configured shipped path must not be globalized over the project override.
    cfg.approvals.transcript_dirs = [str(stale)]
    row = _file(log, cfg)
    yes, _ = H.labels(row["id"])
    _kilo_db(cfg, [_kilo_question(row["text"], yes)], store)

    override = H.harnessreg.project_dir(repo) / "kilo.toml"
    override.parent.mkdir(parents=True, exist_ok=True)
    shipped = (H.harnessreg.HARNESS_DIR / "kilo.toml").read_text()
    override.write_text(
        shipped.replace('session_db = "~/.local/share/kilo/kilo.db"', f'session_db = "{store}"')
    )

    _kilo_db(cfg, [_kilo_question("an unrelated question", yes)], stale)
    reads = []
    real_rows = H.read_only_rows

    def recording_rows(path, *args, **kwargs):
        reads.append(Path(path))
        return real_rows(path, *args, **kwargs)

    monkeypatch.setattr(H, "read_only_rows", recording_rows)
    ok, message = H.attest(log, cfg, row["id"])
    assert ok, message
    assert reads == [store]


def test_configured_sqlite_fallback_requires_a_declared_store_filename(log, cfg, tmp_path):
    """An arbitrary SQLite file is not assigned another harness's storage semantics."""
    unproved_store = tmp_path / "unproved-name.db"
    cfg.approvals.transcript_dirs = [str(unproved_store)]
    row = _file(log, cfg)
    yes, _ = H.labels(row["id"])
    _kilo_db(cfg, [_kilo_question(row["text"], yes)])

    ok, message = H.attest(log, cfg, row["id"])
    assert not ok and message.startswith(H.WAITING)


def test_configured_alias_reads_only_the_declared_store(log, cfg, tmp_path, monkeypatch):
    """An alias needs no guessed semantics: the declared store itself supplies identity/path."""
    descriptor = H.harnessreg.get("kilo")
    assert descriptor is not None and descriptor.transcripts is not None
    store = Path(descriptor.transcripts.session_db).expanduser()
    alias = tmp_path / "session-alias"
    alias.symlink_to(store)
    cfg.approvals.transcript_dirs = [str(alias)]
    row = _file(log, cfg)
    yes, _ = H.labels(row["id"])
    _kilo_db(cfg, [_kilo_question(row["text"], yes)], store)

    reads = []
    real_rows = H.read_only_rows

    def recording_rows(path, *args, **kwargs):
        reads.append(Path(path))
        return real_rows(path, *args, **kwargs)

    monkeypatch.setattr(H, "read_only_rows", recording_rows)
    assert H.attest(log, cfg, row["id"])[0]
    assert reads == [store]


def test_a_configured_declared_path_keeps_its_descriptor_owner(cfg, repo, tmp_path, monkeypatch):
    """A config entry equal to a declared path cannot make that exact store ambiguous."""
    override = tmp_path / "override" / "kilo.db"
    other = "~/other/kilo.db"
    cfg.root = repo
    cfg.approvals.transcript_dirs = [str(override)]
    _kilo_db(cfg, [], override)

    def stores(root=None):
        if root is None:
            return (
                H.harnessreg.TranscriptStore("kilo", "~/.local/share/kilo/kilo.db", "question"),
                H.harnessreg.TranscriptStore("other", other, "question"),
            )
        return (
            H.harnessreg.TranscriptStore("kilo", str(override), "question"),
            H.harnessreg.TranscriptStore("other", other, "question"),
        )

    monkeypatch.setattr(H.harnessreg, "session_stores", stores)
    assert H._session_stores(cfg) == [H._SessionStore("kilo", override, "question")]


@pytest.mark.parametrize("removed", [False, True], ids=["moved", "removed"])
def test_a_superseded_store_cannot_be_reassigned_to_another_harness(
    cfg, repo, tmp_path, monkeypatch, removed
):
    """A stale shipped path disappears with its overridden owner, not under a new namespace."""
    stale = Path("~/.local/share/kilo/kilo.db").expanduser()
    override = tmp_path / "override" / "kilo.db"
    other = "~/other/kilo.db"  # unchanged: fallback can consider only this other declaration
    cfg.root = repo
    cfg.approvals.transcript_dirs = [str(stale)]
    _kilo_db(cfg, [], stale)

    def stores(root=None):
        if root is None:
            return (
                H.harnessreg.TranscriptStore("kilo", "~/.local/share/kilo/kilo.db", "question"),
                H.harnessreg.TranscriptStore("other", "~/other/kilo.db", "question"),
            )
        moved = (
            () if removed else (H.harnessreg.TranscriptStore("kilo", str(override), "question"),)
        )
        return (*moved, H.harnessreg.TranscriptStore("other", str(other), "question"))

    monkeypatch.setattr(H.harnessreg, "session_stores", stores)
    assert H._session_stores(cfg) == []


def test_an_ambiguous_declared_store_is_unavailable(cfg, tmp_path, monkeypatch):
    """Two harness identities for one SQLite path fail closed instead of borrowing a namespace."""
    store = tmp_path / "shared.db"
    _kilo_db(cfg, [], store)
    cfg.approvals.transcript_dirs = []
    monkeypatch.setattr(
        H.harnessreg,
        "session_stores",
        lambda root=None: (
            H.harnessreg.TranscriptStore("first", str(store), "question"),
            H.harnessreg.TranscriptStore("second", str(store), "question"),
        ),
    )

    assert H._session_stores(cfg) == []


def test_a_kilo_deny_label_denies(log, cfg):
    row = _file(log, _kilo_cfg(cfg))
    _, no = H.labels(row["id"])
    _kilo_db(cfg, [_kilo_question(row["text"], no)])
    assert H.attest(log, cfg, row["id"])[0]
    got = C.operator_gate(log, cfg, _canon(), approval_id=row["id"])
    assert not got.ok and "denied" in got.message


def test_a_kilo_text_part_is_not_an_answer(log, cfg):
    """The agent's own word in Kilo is a text part, not a `question` tool part: never an answer."""
    row = _file(log, _kilo_cfg(cfg))
    _kilo_db(cfg, [_kilo_text(f"Approve {row['id']}")])
    ok, message = H.attest(log, cfg, row["id"])
    assert not ok and message.startswith(H.WAITING)


def test_a_kilo_uncompleted_question_is_not_an_answer(log, cfg):
    row = _file(log, _kilo_cfg(cfg))
    _kilo_db(cfg, [_kilo_question(row["text"], None, status="in_progress")])
    ok, message = H.attest(log, cfg, row["id"])
    assert not ok and message.startswith(H.WAITING)


def test_a_malformed_kilo_part_does_not_crash(log, cfg):
    """A `question` part whose metadata is a list, not a dict (the reviewer's crafted row)
    must degrade to WAITING, never raise."""
    row = _file(log, _kilo_cfg(cfg))
    bad = {
        "id": "prt_bad",
        "data": {
            "type": "tool",
            "tool": _kilo_tool(),
            "callID": "call_bad",
            "state": {
                "status": "completed",
                "input": {"questions": [{"question": row["text"]}]},
                "metadata": [["yes"]],
            },
        },
    }
    _kilo_db(cfg, [bad])
    ok, message = H.attest(log, cfg, row["id"])
    assert not ok and message.startswith(H.WAITING)


def test_a_kilo_answer_to_another_request_cannot_be_replayed(log, cfg):
    first = _file(log, _kilo_cfg(cfg))
    _kilo_db(cfg, [_kilo_question(first["text"], H.labels(first["id"])[0])])
    second = _file(log, cfg, _canon(item="T2"))
    assert not H.attest(log, cfg, second["id"])[0]


def test_a_kilo_question_answer_never_satisfies_a_t3_verb(log, cfg):
    t3 = _file(log, _kilo_cfg(cfg), _canon(verb="config.reviewer_command", item="", target=""))
    _kilo_db(cfg, [_kilo_question(t3["text"], H.labels(t3["id"])[0])])
    ok, message = H.attest(log, cfg, t3["id"])
    assert not ok and "never approved over chat" in message


def test_a_kilo_answer_holds_only_while_the_part_is_there(log, cfg):
    row = _file(log, _kilo_cfg(cfg))
    yes, _ = H.labels(row["id"])
    path = _kilo_db(cfg, [_kilo_question(row["text"], yes)])
    assert H.attest(log, cfg, row["id"])[0]
    got = asks_of(_state(log))[row["id"]]
    assert E.verified_level(got, cfg) == 2
    path.unlink()  # the proof is gone (or never was)
    assert E.verified_level(got, cfg) == 1


def test_the_newest_answer_across_both_channels_wins(log, cfg):
    """The age sort in find_all: the person answered once in Claude (older) and once in Kilo
    (older still); find must return the NEWEST, whichever channel held it (roborev finding:
    the sort's own defect class needed a regression test)."""
    root = Path(cfg.approvals.transcript_dirs[0]).parent
    kilo = root / "kilo.db"
    claude = root / "claude"
    cfg.approvals.transcript_dirs = [str(claude), str(kilo)]

    row = _file(log, cfg)
    yes, _ = H.labels(row["id"])

    con = sqlite3.connect(kilo)
    con.execute(
        "CREATE TABLE part (id TEXT PRIMARY KEY, session_id TEXT NOT NULL, "
        "time_created INTEGER NOT NULL, data TEXT NOT NULL)"
    )
    part = _kilo_question(row["text"], yes)
    con.execute(
        "INSERT INTO part (id, session_id, time_created, data) VALUES (?, ?, ?, ?)",
        (part["id"], "ses_test", 1000, json.dumps(part["data"])),  # 1970: oldest
    )
    con.commit()
    con.close()

    cdir = claude / "slug"
    cdir.mkdir(parents=True)
    (cdir / "s1.jsonl").write_text(
        "\n".join(json.dumps(r) for r in [_asked(row["text"]), _answered(row["text"], yes)]) + "\n"
    )
    assert H.find(cfg, row).tool_use_id == "U1"  # 2026-10-23 > 1970: the newer Claude answer


def test_an_answer_in_kilo_to_the_canonical_ask_is_auto_attested_to_approved(log, cfg):
    """The auto-attest loop (B3068414423): after the operator answers the surfaced CANONICAL
    question in Kilo, `attest_pending` attests it without the agent naming the id -- a chat
    answer alone flips the request to approved, no terminal, no `--all` approve."""
    row = _file(log, _kilo_cfg(cfg))
    yes, _ = H.labels(row["id"])
    _kilo_db(cfg, [_kilo_question(row["text"], yes)])
    results = H.attest_pending(log, cfg)
    assert any(r["id"] == row["id"] and r["ok"] for r in results)
    got = asks_of(_state(log))[row["id"]]
    assert got["outcome"] == "approved" and got["via"] == "harness" and got["proof"] == "kilo:prt_1"
    spent = C.operator_gate(log, cfg, _canon(), approval_id=row["id"])
    assert spent.ok and spent.stamp["via"] == "harness" and spent.stamp["level"] == 2


def test_auto_attest_leaves_a_request_without_an_answer_pending(log, cfg):
    """Auto-attest waits, never invents: a pending request with no transcript answer is not
    attested, and the run reports it still waiting."""
    row = _file(log, _kilo_cfg(cfg))
    results = H.attest_pending(log, cfg)
    assert any(r["id"] == row["id"] and not r["ok"] for r in results)
    assert asks_of(_state(log))[row["id"]]["state"] == "pending"


def test_a_free_text_question_answered_in_kilo_is_auto_attested(log, cfg):
    """B031f8330d6: a QUESTION ask (free text) answered in the Kilo `question` part with the
    CANONICAL surfaced text (the id embedded) is found by `scan_kilo` and auto-attested by
    `attest_pending` -- a chat answer alone answers it, no terminal and no `approve --all`.
    Before the fix `find_all` scanned `row['text']` (no id), so `scan_kilo`'s id filter matched
    nothing and the request stayed pending."""
    row = _question(log, _kilo_cfg(cfg))
    surfaced = H._surfaced_question(row)  # the canonical payload question text
    assert surfaced == f"{row['text']} [{row['id']}]"
    _kilo_db(cfg, [_kilo_question(surfaced, "red")])
    results = H.attest_pending(log, cfg)
    assert any(r["id"] == row["id"] and r["ok"] for r in results)
    got = asks_of(_state(log))[row["id"]]
    assert got["outcome"] == E.ANSWERED_WORD and got["answer"] == "red"
    assert H.verify(got, cfg)


def test_a_multiple_choice_question_answered_in_kilo_is_auto_attested(log, cfg):
    """B031f8330d6: a QUESTION ask WITH options, answered in Kilo, is auto-attested too: the
    selected option becomes the outcome, the answer stays empty, and `verify` passes against
    that convention over the Kilo channel (not only the JSONL channel)."""
    row = _question(log, _kilo_cfg(cfg), options=("red", "blue"))
    surfaced = H._surfaced_question(row)
    _kilo_db(cfg, [_kilo_question(surfaced, "red")])
    results = H.attest_pending(log, cfg)
    assert any(r["id"] == row["id"] and r["ok"] for r in results)
    got = asks_of(_state(log))[row["id"]]
    assert got["outcome"] == "red" and got["answer"] == ""
    assert H.verify(got, cfg)


def test_attest_all_over_the_cli_auto_attests(log, cfg, repo):
    """`ddflow approvals attest --all`: one agent-run call after the operator answers attests
    every pending request whose canonical question is answered, no id named."""
    run_cli(repo, "init")
    projects = Path(cfg.approvals.transcript_dirs[0])
    cfgfile = repo / ".ddflow" / "config.toml"
    cfgfile.write_text(cfgfile.read_text() + f"\n[approvals]\ntranscript_dirs = ['{projects}']\n")
    log = EventLog(repo, "bot")
    row = _file(log, Config())
    code, out, err = run_cli(repo, "approvals", "attest", "--all", agent="bot")
    assert code == 2, (out, err)  # nothing answered yet
    d = projects / "slug"
    d.mkdir(parents=True)
    (d / "s.jsonl").write_text("\n".join(json.dumps(r) for r in _approved_row(row)))
    code, out, err = run_cli(repo, "approvals", "attest", "--all", agent="bot")
    assert code == 0, (out, err)
    here = Config()
    here.approvals.transcript_dirs = [str(projects)]
    spent = C.operator_gate(log, here, _canon(), approval_id=row["id"])
    assert spent.ok and spent.stamp["via"] == "harness" and spent.stamp["level"] == 2


def test_attest_with_no_id_and_no_all_is_refused_not_a_misdispatch(log, cfg, repo):
    """`ddflow approvals attest` with no id and no --all returns a usage refusal, never a parse
    error that silently attests an empty id (review finding)."""
    run_cli(repo, "init")
    code, out, err = run_cli(repo, "approvals", "attest", agent="bot")
    assert code == 3 and "request id" in err, (out, err)


def test_attest_all_with_a_positional_id_is_refused(log, cfg, repo):
    """`ddflow approvals attest --all <id>` is refused, not silently ignoring the id (the guard
    mirrors `approve --all` with ids; roborev/round-3 finding)."""
    run_cli(repo, "init")
    code, out, err = run_cli(repo, "approvals", "attest", "--all", "Qwhatever", agent="bot")
    assert code == 3 and "--all" in err, (out, err)


def test_attest_all_reports_a_refused_request_beside_an_attested_one(log, cfg, repo):
    """`attest --all` is not an overall success when one answered request attests and another
    is refused: the refusal is reported, never dropped behind the ok (review finding)."""
    run_cli(repo, "init")
    projects = Path(cfg.approvals.transcript_dirs[0])
    cfgfile = repo / ".ddflow" / "config.toml"
    cfgfile.write_text(cfgfile.read_text() + f"\n[approvals]\ntranscript_dirs = ['{projects}']\n")
    log = EventLog(repo, "bot")
    row = _file(log, Config())  # T2, answerable over chat
    _file(log, Config(), _canon(verb="config.reviewer_command", item="", target=""))  # T3: refused
    d = projects / "slug"
    d.mkdir(parents=True)
    (d / "s.jsonl").write_text("\n".join(json.dumps(r) for r in _approved_row(row)))
    code, out, err = run_cli(repo, "approvals", "attest", "--all", agent="bot")
    assert code == 3, (out, err)  # attested one, refused one: not a clean success
    assert "refused" in err
    got = asks_of(fold(EventLog(repo, "bot").read_all(), strict=False))[row["id"]]
    assert got["outcome"] == "approved" and got["via"] == "harness"


def test_harness_imports_no_http_roots_and_holds_no_http_home_entry():
    """Regression for Baf66b3bd2b: the harness channel reads Kilo's transcript store through
    ``infra.docindex``, not ``sqlite3``/``urllib``, so ``harness.py`` imports no
    ``urllib``/``http``/``socket`` and the http-home ratchet holds no entry for it. A stale
    entry (listed but no matching import) reds ``test_import_contracts``; a re-added import
    belongs in ``ddflow.adapters.http``, never here."""
    import ast
    import tomllib

    here = Path(__file__).resolve().parents[1]
    harness = here / "ddflow" / "services" / "approvals" / "harness.py"
    roots = set()
    for node in ast.walk(ast.parse(harness.read_text("utf-8"))):
        if isinstance(node, ast.Import):
            roots.update(n.name.split(".")[0] for n in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            roots.add(node.module.split(".")[0])
    assert not roots & {"urllib", "http", "socket"}, (
        f"{harness.name} imports {sorted(roots & {'urllib', 'http', 'socket'})}; "
        "the harness channel reads the transcript through infra.docindex, not the network"
    )
    baseline = tomllib.loads(
        (here / "tests" / "guard_baselines" / "importlinter-http-home.toml").read_text("utf-8")
    )
    stale = [
        e
        for e in baseline["ignore_imports"]
        if e.split(" -> ")[0] == "ddflow.services.approvals.harness"
    ]
    assert not stale, f"stale http-home entry for a module that imports none of it: {stale}"
