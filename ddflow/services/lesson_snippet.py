"""The text a brief shows of a lesson: its rule, else its why and how (B69a9a4d431).

17 of 132 lessons carry their action in `why` or `how` and have an empty `rule`; the brief
printed their title and nothing else, so they could not drive anything. ONE function, so the
session brief, the launch brief and a search hit cut a lesson the same way.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any


def snippet(row: Mapping[str, Any], limit: int) -> str:
    """The rule when there is one; else ``why: ... how: ...`` from what is filled. At most
    ``limit`` characters in all, labels included; "" when the lesson has none of the three."""
    rule = str(row.get("rule") or "").strip()
    if rule:
        return rule[:limit]
    parts = [f"{k}: {v}" for k in ("why", "how") if (v := str(row.get(k) or "").strip())]
    return " ".join(parts)[:limit]
