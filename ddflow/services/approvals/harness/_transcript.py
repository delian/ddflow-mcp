"""JSONL transcript discovery and exact-answer extraction.

Reads use ``infra.docindex``; descriptors supply stores. Home lookup uses ``adapters.env``.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from functools import lru_cache
from math import isfinite
from pathlib import Path
from typing import Any

from ....adapters import env as _env
from ....config import Config
from ....core import clock
from ....infra.docindex import is_sqlite_file, transcript_files
from ... import harnessreg
from . import _cache
from ._cache import _batch_get, _content_source, _lines_cached

_listing_cache = _cache._listing_cache  # preserve the old module's patch points
_content_key = _cache._content_key

TOOL = "AskUserQuestion"
CODEX_WORK_QUESTION = "request_user_input_async"
CODEX_REPLY_START = "<send_user_message_question_reply>\n"
CODEX_REPLY_END = "\n</send_user_message_question_reply>"
CODEX_QUESTION_KEY_FIELDS = 3


@dataclass(frozen=True)
class Attested:
    tool_use_id: str
    answer: str
    at: str
    file: str
    channel: str = "transcript"  #: parser identity, independent of any harness/proof string prefix
    order: int = field(default=-1, compare=False)  #: physical row order, not proof identity
    file_order: int | None = field(default=None, compare=False)  #: reader discovery index


def _resolved(raw: str | Path) -> Path:
    try:
        path = Path(raw)
        if str(path) == "~" or str(path).startswith(("~/", "~\\")):
            home = _env.DEFAULT.get("HOME") or _env.DEFAULT.get("USERPROFILE")
            if home:
                path = Path(home) / str(path)[2:]  # tilde alone is the home directory
        try:
            return path.expanduser().resolve()  # aliases of one store are deduplicated
        except (OSError, RuntimeError):
            return path.expanduser().absolute()
    except (OSError, RuntimeError, ValueError):
        return _UNRESOLVED_TRANSCRIPT_ROOT


def _owned_path(raw: str | Path) -> Path | None:
    """Normalize one semantic owner path; an unresolvable marker is never an owner."""
    path = _resolved(raw)
    return None if path.is_relative_to(_UNRESOLVED_TRANSCRIPT_ROOT) else path


_UNRESOLVED_TRANSCRIPT_ROOT = Path("/__ddflow_unresolved_transcript_root__")


def _dirs(cfg: Config) -> list[Path]:
    roots = list(cfg.approvals.transcript_dirs)
    for h in harnessreg.load_in(cfg.root):
        if h.transcripts and not h.transcripts.none:
            roots.extend(h.transcripts.root)
    out: list[Path] = []
    seen: set[Path] = set()
    for root in roots:
        path = _owned_path(root)
        if path is not None and path not in seen:
            seen.add(path)
            out.append(path)
    return out


def _transcript_roots(transcripts: harnessreg.Transcripts, cfg: Config | None) -> list[str]:
    """Declared transcript roots, or the configured fallback when a descriptor has no roots."""
    roots = list(transcripts.root)
    if cfg is not None and not roots:
        roots.extend(cfg.approvals.transcript_dirs)
    return roots


def _native_tools(cfg: Config, path: Path) -> set[str]:
    """Native JSONL operations declared by the descriptors owning this transcript path."""
    hit_path = _owned_path(path)
    tools: set[str] = set()
    if hit_path is None:
        return tools
    for harness in harnessreg.load_in(cfg.root):
        transcripts = harness.transcripts
        if transcripts is None or transcripts.none or not transcripts.question_tool:
            continue
        for root in _transcript_roots(transcripts, cfg):
            owned_root = _owned_path(root)
            try:
                if owned_root is not None and hit_path.is_relative_to(owned_root):
                    tools.add(transcripts.question_tool)
                    break
            except (OSError, RuntimeError, ValueError):
                continue
    return tools


def _files(cfg: Config, since: float) -> list[Path]:
    """Legacy discovery API over the read-only infra.docindex filesystem boundary."""
    return transcript_files(_dirs(cfg), since)


def _is_sqlite(path: Path) -> bool:
    """Legacy header check over infra.docindex; never infer storage from a filename."""
    return is_sqlite_file(path)


def _text(answer: Any) -> str:
    if isinstance(answer, str):
        return answer
    if isinstance(answer, list) and len(answer) == 1 and isinstance(answer[0], str):
        return answer[0]
    return ""


def _answers_of(
    path: str, question_tool: str | tuple[str, ...] = CODEX_WORK_QUESTION
) -> tuple[tuple, ...]:
    """Accepted answers by file stat and declared native operation (bug Bdb4ef97bd5).

    Per-ask scans share one extraction. Changed files or a different operation force a new read;
    an empty operation parses only ordinary AskUserQuestion results.
    """
    tools = (
        tuple(sorted(set(filter(None, question_tool))))
        if isinstance(question_tool, tuple)
        else (question_tool,)
        if question_tool
        else ()
    )
    source = _content_source(path)
    return _batch_get(
        ("answers", path, tools, *source[:4]),
        lambda: _answers_cached(path, tools, *source),
    )


def _note_uses(
    uses: dict[str, tuple[str | None, list[str]]], row: dict[str, Any], content: list
) -> None:
    """Each AskUserQuestion tool_use of an assistant row -> the row's uuid and its questions."""
    for b in content:
        if isinstance(b, dict) and b.get("type") == "tool_use" and b.get("name") == TOOL:
            tool_input = b.get("input") or {}
            asked = tool_input.get("questions") if isinstance(tool_input, dict) else None
            if isinstance(asked, list):
                questions = list(
                    dict.fromkeys(
                        q.get("question")
                        for q in asked
                        if isinstance(q, dict) and isinstance(q.get("question"), str)
                    )
                )
                if questions:
                    call_id = b.get("id")
                    if isinstance(call_id, str) and call_id:
                        uses[call_id] = (row.get("uuid"), questions)


def _note_results(
    out: list,
    uses: dict[str, tuple[str | None, list[str]]],
    row: dict[str, Any],
    content: list,
    ordinal: int,
) -> None:
    """The accepted answers of a user row for exact questions one of its tool_uses asked."""
    for b in content:
        if not (isinstance(b, dict) and b.get("type") == "tool_result"):
            continue
        tid = b.get("tool_use_id")
        if not isinstance(tid, str) or tid not in uses:
            continue
        uuid, questions = uses[tid]
        tool = row.get("toolUseResult")
        perm = row.get("permissionDecision")
        if not (
            uuid
            and isinstance(tool, dict)
            and isinstance(perm, dict)
            and perm.get("decision") == "accept"
            and row.get("sourceToolAssistantUUID") == uuid
        ):
            continue
        answers = tool.get("answers")
        if not isinstance(answers, dict):
            continue
        at = str(row.get("timestamp") or "")
        for question in questions:
            if question and (ans := _text(answers.get(question))):
                out.append((question, tid, ans, at, "transcript", ordinal))


@lru_cache(maxsize=64)
def _answers_cached(
    path: str,
    question_tool: tuple[str, ...],
    mtime_ns: int,
    size: int,
    ctime_ns: int = -1,
    content_digest: bytes = b"",
    content_lines: tuple[str, ...] | None = None,
) -> tuple[tuple, ...]:
    uses: dict[str, tuple[str | None, list[str]]] = {}  # tool_use id -> (uuid, questions)
    codex_calls: dict[str, tuple[str, list] | None] = {}
    codex_accepted: set[str] = set()
    out: list[tuple] = []
    for ordinal, line in enumerate(
        _lines_cached(path, mtime_ns, size, ctime_ns, content_digest, content_lines)
    ):
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, dict):
            continue
        if row.get("type") == "response_item":
            if question_tool:
                _note_codex(out, codex_calls, codex_accepted, row, question_tool, ordinal)
            continue
        message = row.get("message") or {}
        if not isinstance(message, dict):
            continue
        content = message.get("content")
        if not isinstance(content, list):
            continue
        if row.get("type") == "assistant":
            _note_uses(uses, row, content)
        elif row.get("type") == "user":
            _note_results(out, uses, row, content, ordinal)
    return tuple(out)


def _json_field(value: Any, expected: type) -> Any:
    try:
        decoded = json.loads(value)
    except (TypeError, ValueError):
        return expected()
    return decoded if isinstance(decoded, expected) else expected()


def _codex_replies(payload: dict) -> list:
    if payload.get("role") != "user":
        return []
    metadata = payload.get("internal_chat_message_metadata_passthrough")
    content = payload.get("content")
    if not isinstance(metadata, dict) or not isinstance(content, list) or len(content) != 1:
        return []
    parts = metadata.get("content_item_metadata")
    if not isinstance(parts, list) or len(parts) != 1 or not isinstance(parts[0], dict):
        return []
    if metadata.get("content_item_kinds") != ["user.text"] or parts[0].get("provenance") != {
        "type": "user"
    }:
        return []
    part = content[0]
    if not isinstance(part, dict) or part.get("type") != "input_text":
        return []
    value = part.get("text")
    if not isinstance(value, str) or not (
        value.startswith(CODEX_REPLY_START) and value.endswith(CODEX_REPLY_END)
    ):
        return []
    return _json_field(value.removeprefix(CODEX_REPLY_START).removesuffix(CODEX_REPLY_END), list)


def _codex_answer(
    reply: Any, calls: dict[str, tuple[str, list] | None], accepted: set[str]
) -> tuple[str, str, str] | None:
    """``(question title, proof id, answer)`` of one accepted call's reply, or None."""
    if not isinstance(reply, dict):
        return None
    key = _json_field(reply.get("questionItemId"), list)
    if len(key) != CODEX_QUESTION_KEY_FIELDS:
        return None
    question_tool, source, index = key
    if not isinstance(source, str) or source not in accepted or type(index) is not int:
        return None
    call = calls.get(source)
    if call is None:
        return None
    if call[0] != question_tool:
        return None
    questions = call[1]
    if not 0 <= index < len(questions) or not isinstance(questions[index], dict):
        return None
    title = questions[index].get("title")
    options = questions[index].get("options", [])
    answer = reply.get("answer")
    if not (isinstance(title, str) and isinstance(answer, str) and answer):
        return None
    if not isinstance(options, list) or (options and answer not in options):
        return None
    # The proof names the asking tool, then the call and the question's place in it.
    return title, f"{question_tool}:{source}:{index}", answer


def _discard_codex_acceptance(
    out: list,
    calls: dict[str, tuple[str, list] | None],
    accepted: set[str],
    call_id: str,
) -> None:
    """Withdraw the evidence previously accepted under one call ID."""
    accepted.discard(call_id)
    call = calls.get(call_id)
    if call is None:
        return
    prefix = f"{call[0]}:{call_id}:"
    out[:] = [candidate for candidate in out if not candidate[1].startswith(prefix)]


def _note_codex(
    out: list,
    calls: dict[str, tuple[str, list] | None],
    accepted: set[str],
    row: dict,
    question_tool: tuple[str, ...],
    ordinal: int,
) -> None:
    """Bind a native work reply to one call identity, never to a reused ID's stale acceptance."""
    payload = row.get("payload")
    if not isinstance(payload, dict):
        return
    kind = payload.get("type")
    call_id = payload.get("call_id")
    if (
        isinstance(call_id, str)
        and kind == "function_call"
        and payload.get("name") in question_tool
    ):
        if call_id in calls:
            _discard_codex_acceptance(out, calls, accepted, call_id)
            calls[call_id] = None  # reuse is ambiguous: neither its old nor new output is proof
            return
        questions = _json_field(payload.get("arguments"), dict).get("questions")
        calls[call_id] = (payload["name"], questions) if isinstance(questions, list) else None
    elif (
        isinstance(call_id, str)
        and kind == "function_call_output"
        and calls.get(call_id) is not None
    ):
        _discard_codex_acceptance(out, calls, accepted, call_id)
        if _json_field(payload.get("output"), dict).get("accepted") is True:
            accepted.add(call_id)
    elif kind == "message":
        for reply in _codex_replies(payload):
            if found := _codex_answer(reply, calls, accepted):
                out.append((*found, str(row.get("timestamp") or ""), "native", ordinal))


def scan(
    path: Path,
    question: str,
    marker: str,
    question_tool: str | tuple[str, ...] = CODEX_WORK_QUESTION,
) -> list[Attested]:
    """Accepted exact-question answers in extraction order, with parser provenance.

    Direct callers retain the shipped native default. ``marker`` is the ask id, already present
    as a substring of ``question``; caching is by file stat and native operation.
    """
    return [
        Attested(tid, ans, at, str(path), channel=channel, order=ordinal)
        for q, tid, ans, at, channel, ordinal in _answers_of(str(path), question_tool)
        if q == question
    ]


def _scan_page(cfg: Config, path: Path, ask: dict[str, Any], surfaced: str) -> list[Attested]:
    """One file's ordinary/native/typed hits in physical row order.

    A single shared content snapshot keeps channel availability consistent. Any OSError makes
    THIS FILE unavailable: never attest a partial approval from it or cache a negative answer.
    Other, independently readable roots still provide their answers.
    """
    with _cache._page_snapshot(_dirs(cfg)):
        try:
            found = scan(path, surfaced, ask["id"], tuple(sorted(_native_tools(cfg, path))))
            found += scan_typed(path, ask, cfg.approvals.min_digest_chars)
        except OSError:
            return []
        return sorted(found, key=lambda h: h.order)


def _epoch_if_known(at: str) -> float | None:
    """Only a genuinely parseable timestamp has an order; missing/bad times are both unknown."""
    value = clock.epoch(at, default=float("nan"))
    return value if isfinite(value) else None


def _latest_comparable(hits: list[Attested]) -> Attested | None:
    """Bound ordering choices to genuine timestamps and discovery metadata."""
    from ._ordering import _latest_comparable as ordered_latest

    return ordered_latest(hits, _epoch_if_known)


#: What the person types in their own chat: `approve|deny <request id> <first characters of the digest>`
TYPED = re.compile(r"^\s*(approve|deny)\s+(Q[0-9a-f]+)\s+([0-9a-f]+)\s*$", re.IGNORECASE)


def _human_text(row: dict[str, Any]) -> str:
    message = row.get("message") or {}
    if not isinstance(message, dict):
        return ""
    content = message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(
            str(b.get("text", ""))
            for b in content
            if isinstance(b, dict) and b.get("type") == "text"
        )
    return ""


def _typed_of(path: str) -> tuple[tuple, ...]:
    """Every answer the person TYPED in their own chat -- ``(ask id, Approve|Deny, prefix,
    at, uuid)`` -- extracted, cached by the file's stat (bug Bdb4ef97bd5). A user row the
    harness marked ``origin.kind == human`` whose whole text is `approve|deny <request id>
    <digest prefix>`; an agent's text, a tool result, a notification and a quotation in a
    longer message are not such rows."""
    source = _content_source(path)
    return _batch_get(("typed", path, *source[:4]), lambda: _typed_cached(path, *source))


@lru_cache(maxsize=64)
def _typed_cached(
    path: str,
    mtime_ns: int,
    size: int,
    ctime_ns: int = -1,
    content_digest: bytes = b"",
    content_lines: tuple[str, ...] | None = None,
) -> tuple[tuple, ...]:
    out: list[tuple] = []
    for ordinal, line in enumerate(
        _lines_cached(path, mtime_ns, size, ctime_ns, content_digest, content_lines)
    ):
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, dict):
            continue
        origin = row.get("origin") or {}
        if (
            row.get("type") != "user"
            or not isinstance(origin, dict)
            or origin.get("kind") != "human"
        ):
            continue
        m = TYPED.match(_human_text(row))
        if not m or row.get("toolUseResult"):
            continue
        word = "Approve" if m.group(1).lower() == "approve" else "Deny"
        out.append((m.group(2).lower(), word, m.group(3).lower(), str(row.get("timestamp") or ""),
                    str(row.get("uuid", "")), ordinal))  # fmt: skip
    return tuple(out)


def scan_typed(path: Path, ask: dict[str, Any], min_chars: int) -> list[Attested]:
    """Answers the person TYPED in their chat for exactly this ask (bug Bdb4ef97bd5: extracted
    once per process, then filtered, instead of re-walking the file per ask)."""
    found: list[Attested] = []
    for ask_id, word, prefix, at, uuid, ordinal in _typed_of(str(path)):
        if (
            ask_id.lower() != ask["id"].lower()
            or len(prefix) < min_chars
            or not ask["digest"].startswith(prefix)
        ):
            continue
        found.append(
            Attested(
                f"typed:{uuid}",
                f"{word} {ask['id']}",
                at,
                str(path),
                channel="typed",
                order=ordinal,
            )
        )
    return found
