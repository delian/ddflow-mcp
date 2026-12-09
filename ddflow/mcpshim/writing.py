"""Client-facing JSON-RPC output for the MCP soft shim."""

from __future__ import annotations

import json
import math
from typing import Any

from .wire import fail


def _safe_response_id(value):
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if isinstance(value, list):
        return [_safe_response_id(item) for item in value]
    if isinstance(value, dict):
        return {key: _safe_response_id(item) for key, item in value.items()}
    return value


def write_json(shim: Any, obj: dict[str, Any]) -> None:
    """Serialize and flush one reply using the owning shim's existing output state."""
    with shim.out_lock:
        if shim.gone:
            return
        try:
            try:
                text = json.dumps(obj, separators=(",", ":"), allow_nan=False)
            except (
                ValueError,
                TypeError,
            ):  # NaN or Infinity cannot be said in JSON: say that instead
                if "id" not in obj:
                    return  # JSON-RPC forbids answering a notification; drop the bad frame
                rid = _safe_response_id(obj.get("id"))
                text = json.dumps(fail(rid, -32603, "unencodable reply", "unencodable"))
            shim.out.write(text + "\n")
            shim.out.flush()
        except (OSError, ValueError):
            shim.gone = True
