"""B-attest-misses-queued-approval: a line a person sends while the agent is busy is written as a
`queued_command` attachment, not as a user row, and `approvals attest` did not see it."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from ddflow.config import Config
from ddflow.core.handlers.asks import asks_of
from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.services import approval as AP
from ddflow.services.approvals import _typed as T
from ddflow.services.approvals import consume  # noqa: F401 -- harness cannot be imported first
from ddflow.services.approvals import harness as H
from ddflow.services.approvals import request as R
from ddflow.services.approvals.canon import Canon

A, B = ("Qaaaa000001", "0123456789abcdef"), ("Qbbbb000002", "fedcba9876543210")
AT = "2026-12-30T10:41:59Z"


def _row(prompt, attachment=None, **over) -> str:
    """The keys of a row Claude Code 2.1.346 wrote for a person's queued message."""
    row = {
        "type": "attachment",
        "attachment": {
            "type": "queued_command",
            "commandMode": "prompt",
            "humanTurn": True,
            "origin": {"kind": "human"},
            "prompt": prompt,
            **(attachment or {}),
        },
        "isSidechain": False,
        "renderedRole": "system",
        "timestamp": AT,
        "uuid": "u1",
        **over,
    }
    return json.dumps(row)


def _settled(line: str, *asks) -> list[str]:
    typed = T.read([line])
    return [
        hit.answer
        for ask_id, digest in asks or (A,)
        for hit in T.answers(
            typed, "s.jsonl", {"id": ask_id, "digest": digest, "type": "approval"}, 8
        )
    ]


LINE_A, LINE_B = f"approve {A[0]} {A[1][:12]}", f"approve {B[0]} {B[1][:12]}"


@pytest.mark.parametrize("prompt", [LINE_A, [{"type": "text", "text": LINE_A + "\n"}]])
def test_a_line_sent_while_the_agent_was_busy_counts(prompt):
    assert _settled(_row(prompt)) == [f"Approve {A[0]}"]


@pytest.mark.parametrize(
    "prompt",
    [
        f"{LINE_A}\n{LINE_B}",
        f"\n{LINE_A}\n\n  {LINE_B}\n",
        [{"type": "text", "text": LINE_A}, {"type": "text", "text": LINE_B}],
    ],
)
def test_two_lines_in_one_message_both_count(prompt):
    both = [f"Approve {A[0]}", f"Approve {B[0]}"]
    assert _settled(_row(prompt), A, B) == both
    user = {"type": "user", "origin": {"kind": "human"}, "message": {"content": prompt}}
    assert _settled(json.dumps({**user, "timestamp": AT, "uuid": "u2"}), A, B) == both


@pytest.mark.parametrize(
    "attachment",
    [
        {"origin": None},
        {"origin": {"kind": "coordinator"}},
        {"origin": {"kind": "peer", "from": "human"}},
        {"origin": {"kind": "task-notification"}, "commandMode": "task-notification"},
        {"commandMode": "task-notification"},
        {"humanTurn": False},
        {"humanTurn": None},
        {"isMeta": True},
        {"isSidechain": True},
        {"textNotTyped": True},
        {"type": "file"},
    ],
    ids=str,
)
def test_what_the_harness_did_not_mark_as_a_persons_never_counts(attachment):
    assert _settled(_row(LINE_A, attachment)) == []


@pytest.mark.parametrize(
    "over",
    [
        {"isSidechain": True},
        {"isMeta": True},
        {"type": "assistant"},
        {"type": "user"},
        {"type": "queue-operation", "operation": "enqueue", "content": LINE_A},
    ],
    ids=str,
)
def test_nor_does_the_same_text_in_another_kind_of_row(over):
    assert _settled(_row(LINE_A, **over)) == []


@pytest.mark.parametrize(
    "prompt",
    [
        f"He wrote: {LINE_A}",
        f"{LINE_A}\nbut wait for me",
        f"> {LINE_A}\n> {LINE_B}",
        f"{LINE_A}{LINE_B}",
        f"{LINE_A}\ndeny {A[0]} {A[1][:12]}",
        f"{LINE_A}\ndeny {A[0].lower()} {A[1][:12]}",
        f"{LINE_A}\ndeny {A[0]} {A[1][:8]}",
        "",
        None,
        [LINE_A],
        [{"type": "image"}],
    ],
)
def test_a_message_that_holds_more_or_contradicts_itself_settles_nothing(prompt):
    assert _settled(_row(prompt)) == []


def test_an_attachment_that_is_no_table_is_passed_over():
    assert T.read([json.dumps({"type": "attachment", "attachment": f"human {LINE_A}"})]) == ()
    assert T.read(['{"type": "attachment", "origin": {"kind": "human"}}']) == ()


def test_attest_settles_both_requests_of_one_queued_message(repo, tmp_path, monkeypatch):
    for var in ("DDFLOW_AGENT", *AP.HARNESS_MARKERS):
        monkeypatch.delenv(var, raising=False)
    log, cfg = EventLog(repo, "bot"), Config()
    cfg.approvals.transcript_dirs = [str(tmp_path / "projects")]
    rows = []
    for item in ("T1", "T2"):
        canon = Canon(verb="gate.skip.failed_review", agent="bot", item=item, target="critic")
        filed = R.file(log, cfg, fold(log.read_all(), strict=False), canon, reason="r")
        rows.append(asks_of(fold(log.read_all(), strict=False))[filed.id])
    folder = Path(cfg.approvals.transcript_dirs[0]) / "slug"
    folder.mkdir(parents=True)
    typed = "\n".join(f"approve {r['id']} {r['digest'][:12]}" for r in rows)
    (folder / "s.jsonl").write_text(_row([{"type": "text", "text": typed}]) + "\n")
    for r in rows:
        ok, message = H.attest(log, cfg, r["id"])
        assert ok, message
    asks = asks_of(fold(EventLog(repo).read_all(), strict=False))
    assert [asks[r["id"]]["outcome"] for r in rows] == ["approved", "approved"]
