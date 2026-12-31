"""Note a tool call that was refused (`api.refusal_notes`), after its reply is settled."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from ...api.refusal_notes import FAILED as BAD
from ...api.refusal_notes import REFUSED as REF
from ...api.refusal_notes import at_the_end
from ...api.refusal_notes import note as _note
from ...core.outcome import FAIL, OK, REFUSED
from ..mcp_protocol import ok
from ._reply import Document, _text


def _typed(name: str, args: dict[str, Any]) -> str:
    said = (
        f"{k}={v if isinstance(v, str) else json.dumps(v, default=str)}" for k, v in args.items()
    )
    return " ".join([name, *said])


def _reason(result: dict[str, Any]) -> str:
    """The prose block of a refusal: the reason follows the JSON body, or is the only block."""
    said = [str(c.get("text") or "") for c in result.get("content") or () if isinstance(c, dict)]
    return next((x for x in said if x and not x.startswith("{")), said[0] if said else "")


def _not_accepted(result: dict[str, Any]) -> bool:
    """An exit 1 that is no result: its body leads with `refusal` (`_reply._refusal_body`), or is
    the reason alone. A document is a result (`_reply.Document`)."""
    first = next(iter(result.get("content") or ()), {})
    text = first.get("text") or ""
    if isinstance(text, Document):
        return False
    return text.startswith('{"refusal"') or not text.startswith(("{", "["))


def _ask_at_the_end(repo: Path, call: Any, result: Any) -> None:
    """After the answer to a command that ends an item or the lane: what no record settles."""
    done = isinstance(result, dict) and (result.get("_meta") or {}).get("exit") == OK
    done = done and not call.args.get("auto")  # the harness made it: nobody to ask
    command = call.name.removeprefix("ddflow_").replace("_", " ")
    if done and (open_ones := at_the_end(repo, call.agent, command)):
        result["content"].append({"type": "text", "text": open_ones})


def note(repo: Path, call: Any, reply: dict[str, Any]) -> None:
    result = reply.get("result")
    _ask_at_the_end(repo, call, result)
    code = (result.get("_meta") or {}).get("exit") if isinstance(result, dict) else None
    if code != REFUSED and not (code == FAIL and _not_accepted(result)):
        return
    how = REF if code == REFUSED else BAD
    _note(repo, call.agent, _typed(call.name, call.args), _reason(result), how)


def early(server: Any, msg: dict[str, Any], modern: bool, said: str) -> dict[str, Any]:
    """The reply to a call that never ran, because of its name, an argument or its caller's name:
    ``said`` is why. Noted as a refusal is."""
    params = msg.get("params") or {}
    agent, _, args, _ = server._caller(params, dict(params.get("arguments") or {}), modern)
    _note(server.repo, agent, _typed(params.get("name", ""), args), said, BAD, ran=False)
    return ok(msg.get("id"), _text(said, error=True))
