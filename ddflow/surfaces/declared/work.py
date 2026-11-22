"""`ddflow work path|list`: the durable work directory per lane or item, declared once
(RS-durable-work-dir). CLI only for now: the start-cost ceiling leaves no room for an MCP action
(see `_WHY`); no new always-listed tool."""

from __future__ import annotations

import importlib

from ..registry import Command, Param


def _api():
    return importlib.import_module("ddflow.api.workdir")


def _path_text(out, a) -> str:
    return out.data["path"]


def _list_text(out, a) -> str:
    rows = out.data["work"]
    lines = [
        f"{r['name']}  {r['bytes']}{'+' if r['truncated'] else ''} bytes  {r['files']} files"
        + ("  OVER CAP" if r["over"] else "")
        for r in rows
    ]
    if out.data["more"]:
        lines.append(f"... and {out.data['more']} more ([work] list_max)")
    return "\n".join(lines)


_WHY = (
    "the tools/list budget has no room: main sits exactly at the 33200-token session-start ceiling "
    "(tests/test_session_start_budget.py), so an MCP action waits for an operator decision to raise it"
)

COMMANDS: tuple[Command, ...] = (
    Command(
        path=("work", "path"),
        summary="print (and create) the durable work directory of a lane or item",
        reason=_WHY,
        call=lambda repo, a, agent: _api().work_path(repo, a.get("item", "") or "", agent=agent),
        payload=("name", "path", "created", "bytes", "cap"),
        render=_path_text,
        params=(
            Param(
                "item",
                help="Item it concerns.",
                cli_help="the lane or item name (default: your own lane)",
                positional=True,
                nargs="?",
                default="",
            ),
        ),
    ),
    Command(
        path=("work", "list"),
        summary="list the durable work directories with size and cap",
        reason=_WHY,
        call=lambda repo, a, agent: _api().work_list(repo, agent=agent),
        payload=("work", "more"),
        render=_list_text,
        params=(),
    ),
)
