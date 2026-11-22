"""`ddflow work path|list`: the durable work directory per lane or item, declared once
(RS-durable-work-dir). Served over MCP as the `work` action of the existing `ddflow_session`
family (`all=true` lists); `work list` is the CLI spelling of that list."""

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


def _text(out, a) -> str:
    return _list_text(out, a) if "work" in out.data else _path_text(out, a)


def _call(repo, a, agent):
    if a.get("all"):
        return _api().work_list(repo, agent=agent)
    return _api().work_path(repo, a.get("item", "") or "", agent=agent)


COMMANDS: tuple[Command, ...] = (
    Command(
        path=("work", "path"),
        summary="print (and create) the durable work directory of a lane or item; --all lists them",
        tool="ddflow_work_path",
        family="ddflow_session",
        action="work",
        tier="all",
        help_group="What the project remembers",
        description="Path of a lane's or item's durable work dir (default yours), created if "
        "missing; all=true lists them.",
        call=_call,
        payload=("name", "path", "created", "bytes", "cap", "work", "more"),
        render=_text,
        params=(
            Param(
                "item",
                help="Item it concerns.",
                cli_help="the lane or item name (default: your own lane)",
                positional=True,
                nargs="?",
                default="",
            ),
            Param(
                "all",
                type="boolean",
                help="Any state.",
                cli_help="list every work directory with its size instead",
                default=False,
            ),
        ),
    ),
    Command(
        path=("work", "list"),
        summary="list the durable work directories with size and cap",
        reason="the same list is `ddflow_session action=work all=true` over MCP",
        call=lambda repo, a, agent: _api().work_list(repo, agent=agent),
        payload=("work", "more"),
        render=_list_text,
        params=(),
    ),
)
