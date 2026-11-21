"""`ddflow roadmap review`: the periodic review of the work queue, declared once.

One action of the existing `ddflow_view` family on MCP (no new always-listed tool), one command on
the CLI. `lint` reads the queue and reports what the review finds, classified: MECHANICAL findings
(a closed allow-list the review may apply under a snapshot) and PROPOSALS (everything that changes
intent). The engine is `services/roadmap_review`; D-roadmap-review-modes is the decision.
"""

from __future__ import annotations

import importlib

from ...core import outcome as O
from ..registry import CliPolicy, Command, Param

#: Rows shown per class in the text view; `--json` and the MCP payload carry every finding.
SHOWN = 15


def _call(repo, args, agent):
    return importlib.import_module("ddflow.api.roadmap").review(repo, args, agent)


def _text(out, a) -> str:
    d = out.data
    if "findings" not in d:
        return out.reason
    lines = [out.reason]
    limit = SHOWN if d.get("limit") is None else d["limit"]  # 0 lists every row
    for cls in ("mechanical", "skipped", "proposal"):
        rows = [f for f in d["findings"] if f["class"] == cls]
        if not rows:
            continue
        lines.append(f"{cls} ({len(rows)}):")
        shown = rows if limit == 0 else rows[:limit]
        for f in shown:
            why = f"  [{f['skipped']}]" if f.get("skipped") else ""
            lines.append(f"  {f['kind']}  {' '.join(f['ids'])}: {f['detail']}{why}")
        if len(shown) < len(rows):
            lines.append(f"  ... and {len(rows) - len(shown)} more (--limit 0 lists all)")
    counts = ", ".join(f"{k}: {n}" for k, n in d["counts"].items())
    lines.append(f"found: {counts}")
    lines += [f"note  {n}" for n in d["notes"]]
    return "\n".join(lines)


COMMANDS: tuple[Command, ...] = (
    Command(
        path=("roadmap", "review"),
        summary="the periodic review of the work queue: lint reports what it finds, mechanical findings and proposals",
        tool="ddflow_roadmap_review",
        family="ddflow_view",
        action="roadmap",
        tier="all",
        help_group="Reading the queue",
        description="Roadmap review of the open queue. lint: read-only report of mechanical findings and proposals.",
        wire_shape=((["roadmap", "review"], {})),
        call=_call,
        payload=("action", "items", "by_class", "counts", "notes", "findings"),
        render=_text,
        cli=CliPolicy(shown=(O.OK, O.NOTHING)),
        params=(
            Param(
                "action",
                positional=True,
                nargs="?",
                default="lint",
                choices=("lint",),
                help="lint (default).",
                cli_help="lint (default): report what the review finds, change nothing",
            ),
            Param(
                "limit",
                type="integer",
                help="Rows per class in the text view (0 = all).",
                default=SHOWN,
                cli_help="rows shown per class in the text view (default 15; 0 = all)",
            ),
        ),
        tool_order=("action", "limit"),
    ),
)
