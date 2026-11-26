"""The `[next]` section: lane planning on `ddflow next` (NX-next-lanes).

Re-exported from `ddflow.config`, which assembles `Config` from every section."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from ._docs import declare, int_at_least, knob

_HOW = (
    "Change it for the project (`ddflow config next.{k} ...`), for this machine (add --local), "
    "or over MCP with `ddflow_configure`."
)


def _weights_problem(v: Any) -> str:
    """Why ``v`` is not a table of size label -> whole weight of one or more ("" when it is)."""
    if not isinstance(v, dict):
        return "a table of size label -> weight, e.g. { S = 1, M = 2, L = 3 }"
    seen: set[str] = set()
    for k, w in v.items():
        if not isinstance(k, str) or not k.strip():
            return f"size label {k!r} must be a non-empty string"
        if k.strip().upper() in seen:
            return f"size label {k!r} repeats another (labels match case-insensitively)"
        seen.add(k.strip().upper())
        if isinstance(w, bool) or not isinstance(w, int) or w < 1:
            return f"weight of {k!r} must be a whole number of one or more, not {w!r}"
    return ""


@declare("next")
@dataclass
class NextConfig:
    """Lane planning (`ddflow next --lanes N`, `--related ITEM`, `--independent-of ITEMS`)."""

    shared_ok_globs: list[str] = knob(
        factory=list,
        doc="Hot shared files that never force two items into one lane when `ddflow next --lanes` / `--related` / `--independent-of` plan lanes: files nearly every item touches (a changelog, a hub module, a golden snapshot) that would otherwise join the whole queue into one lane. `[lease] shared_globs` (and the other shared lists) count too; this adds to them without making the files lease-shared. Empty by default. "
        + _HOW.format(k="shared_ok_globs"),
    )
    per_lane: int = knob(
        6,
        doc="Most items one lane of `ddflow next --lanes N` holds when `--per-lane` (MCP `per_lane`) is not given (default 6). A group of linked items longer than a lane's room is cut and its tail listed as deferred behind that lane, never spread to another. "
        + _HOW.format(k="per_lane"),
        check=int_at_least(1),
    )
    size_weights: dict[str, int] = knob(
        factory=lambda: {"S": 1, "M": 2, "L": 3},
        doc="How much an item tagged `size:<label>` weighs when `ddflow next --lanes` balances lanes (default { S = 1, M = 2, L = 3 }; labels match case-insensitively). Add or change labels to fit how the project sizes work (e.g. XL = 5). "
        + _HOW.format(k="size_weights"),
        check=_weights_problem,
    )
    unsized_weight: int = knob(
        2,
        doc="What an item without a known `size:` tag weighs when `ddflow next --lanes` balances lanes (default 2, an M). "
        + _HOW.format(k="unsized_weight"),
        check=int_at_least(1),
    )
