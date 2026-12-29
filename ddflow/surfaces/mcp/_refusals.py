"""Note a tool call that was refused (`api.refusal_notes`), after its reply is settled."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from ...api.refusal_notes import note as _note
from ...core.outcome import FAIL, REFUSED


def _reason(result: dict[str, Any]) -> str:
    """The prose block of a refusal: the reason follows the JSON body, or is the only block."""
    said = [str(c.get("text") or "") for c in result.get("content") or () if isinstance(c, dict)]
    return next((x for x in said if x and not x.startswith("{")), said[0] if said else "")


def _not_accepted(result: dict[str, Any]) -> bool:
    """An exit 1 that is no result: its body leads with `refusal` (`_reply._refusal_body`), or is
    the reason alone."""
    first = next(iter(result.get("content") or ()), {})
    text = str(first.get("text") or "")
    return text.startswith('{"refusal"') or not text.startswith(("{", "["))


def note(repo: Path, call: Any, reply: dict[str, Any]) -> None:
    result = reply.get("result")
    code = (result.get("_meta") or {}).get("exit") if isinstance(result, dict) else None
    if code != REFUSED and not (code == FAIL and _not_accepted(result)):
        return
    args = " ".join(
        f"{k}={v if isinstance(v, str) else json.dumps(v, default=str)}"
        for k, v in call.args.items()
    )
    how = "refused" if code == REFUSED else "failed"
    _note(repo, call.agent, f"{call.name} {args}".strip(), _reason(result), how)
