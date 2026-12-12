"""`correct` -- replace a wrongly recorded value, history kept (REC-correct-surface).

Declared once: the CLI verb `ddflow correct` and the MCP action `ddflow_task action=correct`
(the old-name tool `ddflow_correct` stays callable as a hidden alias; the family adds no
top-level tool, so the `tools/list` byte budget is untouched). The writer and the permission
model are `api/record_correct.py` (D-correction-permissions-2).
"""

from __future__ import annotations

import importlib
import json
from pathlib import Path

from ...core import outcome as O
from ...core.outcome import OK
from ..registry import CliPolicy, Command, Param, by_tool
from ..tools._common import _answer, _api  # noqa: F401 -- _api names the api package lazily


def _text_of(a: dict, nearest: str) -> tuple[str | None, str]:
    """(text, why not): the new text, from `--text` or read from `--from-file`."""
    path = a.get("from_file") or ""
    if path and a.get("text") is not None:
        return None, f"give --text or --from-file, not both. {nearest}"
    if path:
        try:
            return Path(path).read_text(), ""
        except (OSError, ValueError) as exc:  # ValueError: bytes that are not text
            why = getattr(exc, "strerror", "") or exc
            return None, f"cannot read {path} as text: {why}. {nearest}"
    if a.get("text") is None:
        return None, f"give the new text: --text TEXT or --from-file PATH. {nearest}"
    return str(a["text"]), ""


def _one_record(raw, evidence: dict) -> str:
    """The id of one batch entry: an id, or `{"id": ..., "evidence": ...}` (as JSON text over
    MCP and `--ids`, as an object in a batch file). ``evidence`` collects what it carries."""
    if isinstance(raw, str) and raw.lstrip().startswith("{"):
        raw = json.loads(raw)
    if isinstance(raw, dict):
        rid = str(raw.get("id") or "")
        if raw.get("evidence"):
            evidence[rid] = str(raw["evidence"])
        return rid
    return str(raw)


def _as_list(given) -> list:
    """The records given as `--ids` / `edits`: a list, ONE mapping (one entry), or one string
    that is a JSON list, one JSON object (its evidence may hold commas, so it is never split)
    or `id,id`. Anything else is not a list of records."""
    if isinstance(given, dict):
        return [given]
    if isinstance(given, list | tuple):
        return list(given)
    if not isinstance(given, str):
        raise ValueError(f"{given!r} is not a list of ids")
    text = given.strip()
    if text.startswith("["):
        parsed = json.loads(text)
        if not isinstance(parsed, list):
            raise ValueError("not a list")
        return parsed
    return [text] if text.startswith("{") else [i.strip() for i in text.split(",") if i.strip()]


def _given(a: dict) -> bool:
    """Did the call name a list of records (`--ids`, `edits` or `--batch`)?"""
    return bool(a.get("ids") or a.get("edits") or a.get("batch"))


def _batch_of(a: dict, nearest: str) -> tuple[dict | None, str]:
    """(the batch, why not): the list from `--ids` and/or `--batch FILE`; a flag given beside
    the file wins over the file's own `field`, `text`, `reason` and `kind`."""
    spec: dict = {}
    if path := a.get("batch") or "":
        if not isinstance(path, str):  # a caller with no file sends the list itself: `edits`
            return None, f"--batch names a file; pass the records themselves as `edits`. {nearest}"
        try:
            spec = json.loads(Path(path).read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            why = getattr(exc, "strerror", "") or exc
            return None, f"cannot read {path} as a JSON batch: {why}. {nearest}"
        if not isinstance(spec, dict) or not isinstance(spec.get("records"), list):
            return None, (
                f'{path} is not a batch: {{"field": ..., "text": ..., "reason": ..., '
                f'"records": ["ID", {{"id": "ID", "evidence": "where the value comes from"}}]}}. '
                f"{nearest}"
            )
    evidence: dict[str, str] = {}
    try:
        given = [*_as_list(a.get("ids") or []), *_as_list(a.get("edits") or [])]
        ids = [_one_record(r, evidence) for r in [*spec.get("records", []), *given]]
    except ValueError as exc:
        return None, f"a batch entry is not an id or a JSON object with an id: {exc}. {nearest}"
    out = {"ids": ids, "evidence": evidence}
    for name in ("field", "reason", "kind"):
        given = a.get(name)
        out[name] = given if given not in (None, "") else spec.get(name, "")
    # The text is the one value where "" is a value (clear the field): only ABSENT is missing.
    out["text"] = a["text"] if a.get("text") is not None else spec.get("text")
    return out, ""


def _batch_call(repo, a: dict, agent: str):
    RB = importlib.import_module("ddflow.api.record_correct_batch")
    approval = a.get("approval", "") or ""
    if a.get("id"):
        return O.failed(
            RB.VERB, f"name ONE record, or a list (--ids, --batch, edits), not both. {RB.NEAREST}"
        )
    if not _given(a):
        # Only an approval id: list the batch that request is of (read-only).
        return RB.batch_show(repo, approval, agent=agent)
    if a.get("from_file"):
        return O.failed(RB.VERB, f"a batch takes its text from --text or its file. {RB.NEAREST}")
    b, why = _batch_of(a, RB.NEAREST)
    if b is None:
        return O.failed(RB.VERB, why)
    if b["text"] is None:
        return O.failed(RB.VERB, f"give the new text: --text TEXT. {RB.NEAREST}")
    return RB.correct_batch(
        repo,
        b["ids"],
        field=str(b["field"] or ""),
        text=b["text"],
        reason=str(b["reason"] or ""),
        kind=str(b["kind"] or ""),
        secret=bool(a.get("secret")),
        approval=approval,
        agent=agent,
        evidence=b["evidence"],
    )


def correct_call(repo, a: dict, agent: str):
    # By name at call time: the tool table must load without the api (test_declared_commands).
    RC = importlib.import_module("ddflow.api.record_correct")
    approval = a.get("approval", "") or ""
    listing = not a.get("id") and approval not in ("", "request")
    if _given(a) or listing:
        return _batch_call(repo, a, agent)
    if not a.get("id"):
        return O.failed(RC.VERB, f"name the record to correct. {RC.NEAREST}")
    text, why = _text_of(a, RC.NEAREST)
    if text is None:
        return O.failed(RC.VERB, why)
    return RC.correct_one(
        repo,
        a["id"],
        field=a.get("field", "") or "",
        text=text,
        reason=a.get("reason", "") or "",
        kind=a.get("kind", "") or "",
        secret=bool(a.get("secret")),
        approval=approval,
        agent=agent,
    )


_ONE = ("id", "record_kind", "fields", "why", "old_text_in_log", "follow_ups")
_BATCH = ("corrected", "skipped", "why", "approval", "uses_left", "old_text_in_log", "follow_ups")
_LISTED = ("approval", "field", "request_state", "uses_left", "records")


def correct_payload(d: dict) -> tuple[str, ...]:
    """The fields of the form that ran: one record, a batch, or (an approval id alone) the
    list of a batch request. The MCP handler asks with the call's ARGUMENTS and the CLI with the
    outcome's DATA, so the form is read from either."""
    batch = bool(d.get("ids") or d.get("edits") or "corrected" in d)
    if "request_state" in d or not (d.get("id") or batch):
        return _LISTED
    return _BATCH if batch else _ONE


def _batch_text(d: dict) -> str:
    if "request_state" in d:
        rows = [
            f"  {r['kind']} {r['id']}: {r['old']!r} -> {r['new']!r} ({r['state']}"
            + (f", now {r['now']!r}" if r["state"] == "changed" else "")
            + ")"
            for r in d["records"]
        ]
        head = (
            f"batch correction request {d['approval']} ({d['request_state']}, "
            f"{d['uses_left']} use(s) left): {len(rows)} record(s), field {d['field']}"
        )
        return "\n".join([head, *rows])
    lines = [f"corrected {len(d['corrected'])} record(s): {', '.join(d['corrected'])}"]
    lines += [f"  skipped {s['id']}: {s['why']}" for s in d["skipped"]]
    return "\n".join([*lines, f"  (reason: {d['why']})", f"  {d['follow_ups']}"])


def correct_text(out, a) -> str:
    d = out.data
    if "corrected" in d or "request_state" in d:
        return _batch_text(d)
    return (
        f"corrected {d['record_kind']} {d['id']}: {', '.join(d['fields'])} (reason: {d['why']})\n"
        f"  {d['follow_ups']}"
    )


COMMANDS: tuple[Command, ...] = (
    Command(
        path=("correct",),
        summary="correct a wrongly recorded value, history kept",
        tool="ddflow_correct",
        tier="all",
        family="ddflow_task",
        action="correct",
        description=(
            "Correct a value recorded wrongly in a bug, lesson, research note, decision, memory, "
            "session, task or phase (also a completion's author_model or sha) by writing a "
            "`record.corrected` event; the record and completion report then show the new text, "
            "with an audit entry of who, when and why. NOT a removal: the old text stays in the event "
            "log, and a leaked secret needs a physical scrub of the log (a person's act) and rotation at "
            "its source. An agent corrects a record it authored and a record on an item it holds a "
            "lease on; anything else needs the operator (approval=request, the person answers "
            "in chat, then re-run with the approval id; `edits`, a JSON array of {id, evidence}, "
            "puts many records in ONE request, spent per record, a record changed since then "
            "skipped). The reason says why it was wrong, "
            "never what it was. The new text is redacted as every write is. `secret` keeps "
            "digests of the values out of the audit entry."
        ),
        flag_exempt={
            "--from-file": "reads a local file; over MCP the new text is passed as `text`",
            "--batch": "reads a local file; over MCP the records are passed as `edits`",
            "--ids": "a repeated flag; over MCP the list is the family's existing `edits`",
        },
        call=correct_call,
        payload=correct_payload,
        render=correct_text,
        cli=CliPolicy(shown=(OK,)),
        params=(
            Param(
                "id",
                help="The record to correct.",
                cli_help="the record to correct (a list: --ids or --batch)",
                positional=True,
                nargs="?",
                default="",
            ),
            Param(
                "ids",
                help="",
                cli_help="a record of a batch (repeat): same field, text and reason for all, ONE approval request listing every record",
                repeat=True,
                cli_only=True,
            ),
            Param(
                "edits",
                help="JSON array of records, each with an 'id'.",
                cli_help='the records of a batch as JSON text: [{"id": ..., "evidence": ...}]',
                default="",
            ),
            Param(
                "batch",
                help="",
                cli_help='a JSON batch file: {"field", "text", "reason", "records": [ID | {"id", "evidence"}]}',
                default="",
                cli_only=True,
            ),
            Param(
                "field",
                help="The field to replace: title, body, tags, ... or a kind's own.",
                cli_help="the field to replace (body, title, summary, author_model, ...)",
                default="",
                tool_required=True,
            ),
            Param(
                "text",
                help="The new text.",
                cli_help="the new text (or --from-file)",
                default=None,
                exclusive="source",
                tool_required=True,
            ),
            Param(
                "from_file",
                help="",
                cli_help="read the new text from this file",
                default="",
                cli_only=True,
                exclusive="source",
            ),
            Param(
                "reason",
                help="Why the value was wrong. Required. Never the old value.",
                cli_help="why it was wrong (required; never the old value)",
                default="",
                tool_required=True,
            ),
            Param(
                "kind",
                help="The record kind, when the id names more than one.",
                cli_help="the record kind, when the id names more than one",
                default="",
            ),
            Param(
                "secret",
                type="boolean",
                help="The value may be a secret: keep every digest of it out of the audit entry.",
                cli_help="the value may be a secret: keep digests of it out of the audit entry",
            ),
            Param(
                "approval",
                help="An agent correcting another agent's record: 'request' asks the operator, then the approval id they answered.",
                cli_help="an agent: 'request' files an approval request (the operator answers in chat), then the approval id; a person corrects directly. Alone, the id of a batch request lists its records",
                default="",
            ),
        ),
        # An id no record holds: both surfaces refuse the same way and write nothing, so the
        # wire-shape check can run the writer twice.
        wire_shape=(
            ["correct", "NOPE", "--field", "body", "--text", "x", "--reason", "r"],
            {"id": "NOPE", "field": "body", "text": "x", "reason": "r"},
        ),
        tool_order=("id", "edits", "field", "text", "reason", "kind", "secret", "approval"),
    ),
)


BY_TOOL = by_tool(COMMANDS)
