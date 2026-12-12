"""The session HTTP protocol a lane backend speaks (CP-backend-opencode): pure, no I/O.

A coding-agent server that exposes sessions over HTTP (a `serve` command, one route to queue a
prompt, one to abort, a status map, a child-session list, a message list and an SSE event stream)
is steered the same way whatever agent it is. Routes are data (`DEFAULT_ROUTES`, overridable by
`[lanes].http_routes`); the facts are written from the server's own API document and are
UNVERIFIED against a recorded exchange (`docs/ddflow/lane-backend-http.md`).
"""

from __future__ import annotations

import base64
import json
import re
from collections.abc import Iterable
from typing import Any

#: name -> (method, path); `{id}` is the session id.
DEFAULT_ROUTES: dict[str, tuple[str, str]] = {
    "prompt": ("POST", "/session/{id}/prompt_async"),
    "abort": ("POST", "/session/{id}/abort"),
    "status": ("GET", "/session/status"),
    "children": ("GET", "/session/{id}/children"),
    "messages": ("GET", "/session/{id}/message"),
    "events": ("GET", "/event"),
}
#: routes that act on one session (their path carries `{id}`); the others are server-wide.
PER_SESSION = frozenset({"prompt", "abort", "children", "messages"})
METHODS = ("GET", "POST", "PUT", "DELETE", "PATCH")
_ID = re.compile(r"[A-Za-z0-9._-]{1,200}")


def routes_from(overrides: Iterable[str]) -> tuple[dict[str, tuple[str, str]], list[str]]:
    """The routes with ``name=METHOD /path`` overrides applied, and a problem per bad entry."""
    routes = dict(DEFAULT_ROUTES)
    problems: list[str] = []
    for entry in overrides or ():
        name, eq, rest = str(entry).partition("=")
        method, _, path = rest.strip().partition(" ")
        path = path.strip()
        if not eq or name.strip() not in DEFAULT_ROUTES:
            problems.append(f"{entry!r}: name is one of {sorted(DEFAULT_ROUTES)}")
        elif method not in METHODS or not path.startswith("/"):
            problems.append(f"{entry!r}: want name=METHOD /path")
        elif (name.strip() in PER_SESSION) != ("{id}" in path):
            need = "must" if name.strip() in PER_SESSION else "must not"
            problems.append(f"{entry!r}: the {name.strip()} route {need} contain {{id}}")
        else:
            routes[name.strip()] = (method, path)
    return routes, problems


def plain_id(value: object) -> bool:
    """``True`` for a session id that is a plain token (it is data from a server): the one test
    both a path fill and a children reply use."""
    return isinstance(value, str) and bool(_ID.fullmatch(value)) and set(value) != {"."}


def fill(path: str, session: str) -> str:
    """``path`` with ``{id}`` replaced; the id must be a plain token (it is data from a server)."""
    if not plain_id(session):
        raise ValueError("not a plain session id")
    return path.replace("{id}", session)


def basic_auth(user: str, password: str) -> str:
    return "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()


def _sse_noop(lines: list[str]) -> bool:
    """Whether every significant line is a no-op field understood by this backend."""
    fields = [line for line in lines if line.strip() and not line.startswith(":")]
    return all(line.partition(":")[0] in ("data", "event", "id", "retry") for line in fields)


def parse_sse(text: str) -> tuple[list[dict[str, Any]], int]:
    """JSON objects from ``data:`` frames and the count of malformed or markup frames."""
    out: list[dict[str, Any]] = []
    dropped = 0
    # split on LF only (after CRLF): str.splitlines would cut a JSON string at U+2028
    for frame in re.split(r"\n\n", text.replace("\r\n", "\n").replace("\r", "\n")):
        lines = frame.split("\n")
        data = "\n".join(line[5:].lstrip() for line in lines if line.startswith("data:"))
        if not data:
            # Empty data and known no-op fields are quiet; any other body is a broken stream.
            dropped += not _sse_noop(lines)
            continue
        try:
            obj = json.loads(data)
        except ValueError:
            obj = None
        if isinstance(obj, dict):
            event_error = any(
                line.startswith("event:") and line[6:].strip() == "error" for line in lines
            )
            kind = obj.get("type")
            is_error = (
                event_error
                or kind in ("error", "session.error")
                or (
                    not isinstance(kind, str)
                    and any(key in obj for key in ("error", "message", "detail", "code"))
                )
            )
            if is_error and not event_session(obj):
                dropped += 1
            else:
                out.append(obj)
        else:
            dropped += 1
    return out, dropped


def _get(obj: Any, *keys: str) -> Any:
    for k in keys:
        obj = obj.get(k) if isinstance(obj, dict) else None
    return obj


def _kind(event: dict[str, Any]) -> str:
    k = event.get("type")
    return k if isinstance(k, str) else ""


def event_session(event: dict[str, Any]) -> str:
    """The session an event belongs to ("" for a server-wide one)."""
    for path in (
        ("properties", "sessionID"),
        ("properties", "info", "sessionID"),
        ("properties", "part", "sessionID"),
    ):
        if isinstance(v := _get(event, *path), str):
            return v
    if _kind(event).startswith("session.") and isinstance(
        v := _get(event, "properties", "info", "id"), str
    ):
        return v
    return ""


def for_session(events: Iterable[dict[str, Any]], session: str) -> list[dict[str, Any]]:
    return [e for e in events if event_session(e) == session]


def summarize(events: Iterable[dict[str, Any]], session: str) -> dict[str, Any]:
    """State, last text, cost and tokens of ``session`` read from its events."""
    mine = for_session(events, session)
    state, text, error = "unknown", "", ""
    cost, tokens = 0.0, 0
    for e in mine:
        kind = _kind(e)
        if kind == "session.idle":
            state = "idle"
        elif kind == "session.error":
            state = "error"
            error = str(_get(e, "properties", "error", "data", "message") or "error")
        elif kind in ("message.updated", "message.part.updated"):
            if state in ("idle", "unknown"):
                state = "busy"  # work seen and no idle after it, even in a window cut mid-turn
            if isinstance(t := _get(e, "properties", "part", "text"), str):
                text = t
            info = _get(e, "properties", "info")
            if isinstance(info, dict) and isinstance(info.get("cost"), int | float):
                cost += float(info["cost"])
                tokens += _tokens(info)
    return {"state": state, "text": text, "error": error, "cost": cost, "tokens": tokens,
            "events": len(mine)}  # fmt: skip


def _tokens(info: dict[str, Any]) -> int:
    t = info.get("tokens")
    if not isinstance(t, dict):
        return 0
    return sum(v for k in ("input", "output") if isinstance(v := t.get(k), int))


def last_report(messages: Any) -> dict[str, Any]:
    """Last assistant text, and the summed cost and tokens of every assistant message."""
    text, cost, tokens = "", 0.0, 0
    for m in messages if isinstance(messages, list) else ():
        info = _get(m, "info")
        if not isinstance(info, dict) or info.get("role") != "assistant":
            continue
        if isinstance(info.get("cost"), int | float):
            cost += float(info["cost"])
        tokens += _tokens(info)
        parts = [
            p["text"]
            for p in (m.get("parts") or ())
            if isinstance(p, dict) and p.get("type") == "text" and isinstance(p.get("text"), str)
        ]
        if parts:
            text = "\n".join(parts)
    return {"text": text, "cost": cost, "tokens": tokens}


def state_of(statuses: Any, session: str) -> str:
    """`busy`, `retry` or `idle`; a session absent from the map is idle (UNVERIFIED: the map is
    read as listing only the sessions that are working)."""
    row = statuses.get(session) if isinstance(statuses, dict) else None
    kind = row.get("type") if isinstance(row, dict) else None
    return kind if isinstance(kind, str) and kind else "idle"


def child_ids(rows: Any) -> list[str]:
    """The ids of a children reply. Every row must be an object with a plain, non-empty string id;
    a malformed row raises `ValueError` (never skipped: a skipped child is a session left running
    while the caller reports "nothing to abort")."""
    if not isinstance(rows, list):
        raise ValueError("the children reply is not a list")
    out: list[str] = []
    for row in rows:
        kid = row.get("id") if isinstance(row, dict) else None
        if not plain_id(kid):
            raise ValueError("the children reply has a row without a plain session id")
        out.append(str(kid))
    return out


def session_of(foreign: Iterable[Any]) -> str:
    """The session id recorded on a lane: `http-session/session-id` first, else any
    ``<harness>/session-id`` (newest last in the ledger, so the last one wins)."""
    ids = [f for f in foreign if f.kind == "session-id"]
    for f in reversed(ids):
        if f.backend == "http-session":
            return f.value
    return ids[-1].value if ids else ""
