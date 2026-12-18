"""What a descriptor's agent-service keys (`[headless] standalone_*`, `lane_end_*`) may hold.

Read by the descriptor loader (``harnessv2``), which refuses a table with a problem.
"""

from __future__ import annotations

import re
from typing import Any

#: A ``*_since`` value: dotted whole numbers.
_VERSION = re.compile(r"\d+(?:\.\d+)*")


def _since(v: Any) -> bool:
    return isinstance(v, str) and bool(_VERSION.fullmatch(v))


#: The private-server flag and the end-of-lane command: key -> (the fact it needs, valid, why).
_SERVICE_RULES: dict[str, tuple[str, Any, str]] = {
    "standalone_since": ("standalone_flag", _since, "must be a dotted version such as 2.4"),
    "lane_end_since": ("lane_end_argv", _since, "must be a dotted version such as 2.4"),
    "lane_end_argv": (
        "lane_end_timeout_s",
        lambda v: isinstance(v, list) and len(v) > 1 and all(isinstance(w, str) and w for w in v),
        "must be the binary and at least one more word",
    ),
    "lane_end_when": (
        "lane_end_argv",
        lambda v: isinstance(v, str) and v[:1] not in "/~" and ".." not in v.split("/"),
        "must be a path inside the lane home",
    ),
    "lane_end_pid_key": ("lane_end_when", lambda v: isinstance(v, str), "must be a JSON key"),
    "lane_end_timeout_s": ("lane_end_argv", lambda v: type(v) is int and v > 0, "must be > 0"),
}


def problem(table: dict) -> str:
    """Why the table's agent-service keys cannot be used; "" when they can."""
    for key, (fact, valid, why) in _SERVICE_RULES.items():
        val = table.get(key)
        if val in (None, "", []):
            continue
        if fact and not table.get(fact):
            return f"headless.{key} needs headless.{fact}"
        if not valid(val):
            return f"headless.{key} {why}"
    return ""
