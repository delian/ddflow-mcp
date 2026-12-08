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
    # Never reach the machine's real Kilo store (it is live and huge) from these tests: the
    # Kilo tests below point transcript_dirs at their own SQLite file instead.
    monkeypatch.setattr(H, "KILO_DB", tmp_path / "kilo-does-not-exist.db")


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


def _state_row(log, ask_id):
    return H.E.get(fold(log.read_all(), strict=False), ask_id)


def test_codex_work_question_reply_is_bound_to_the_native_call(log, cfg, monkeypatch):
    row = _file(log, cfg)
    codex_root = Path(cfg.approvals.transcript_dirs[0]) / "codex-sessions"
    cfg.approvals.transcript_dirs = [str(codex_root)]
    monkeypatch.setattr(
        H.harnessreg,
        "load",
        lambda: [SimpleNamespace(id="codex", transcripts=SimpleNamespace(root=(str(codex_root),)))],
    )
    question = H.payload(row, cfg)["questions"][0]["question"]
    yes, no = H.labels(row["id"])
    tool = "request_user_input_async"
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
        "load",
        lambda: [SimpleNamespace(id="codex", transcripts=SimpleNamespace(root=(str(codex_root),)))],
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
        "data": {"type": "tool", "tool": H.KILO_TOOL, "callID": "call_1", "state": state},
    }


def _kilo_text(text, pid="prt_txt"):
    """A Kilo text part: what the AGENT wrote. It is not a question tool part, so it is not
    an answer, however it is worded."""
    return {"id": pid, "data": {"type": "text", "text": text}}


def _kilo_db(cfg, parts):
    """A minimal `part` table shaped like Kilo's store, at the path `transcript_dirs` names."""
    import time as _time

    path = Path(cfg.approvals.transcript_dirs[0])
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
