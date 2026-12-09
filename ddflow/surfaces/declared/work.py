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


def _tmp_text(out, a) -> str:
    d = out.data
    where = "the system temp directory (opted in)" if d["system"] else d["lane_dir"]
    lines = [
        f"temp folder of lane {d['lane']}: {where}",
        f"  {d['bytes']}{'+' if d['truncated'] else ''} bytes in {d['files']} files, cap "
        f"{d['cap']} ([tmp].max_bytes)" + ("  OVER CAP" if d["over"] else ""),
    ]
    if d.get("unmeasured"):  # not a size: a ci run is refused until it can be measured
        lines.append(f"  NOT MEASURED: {d['unmeasured']}")
    lines += [f"  {t['name']}  {t['bytes']} bytes" for t in d["top"]]
    if "removed" in d:
        lines.append(f"  removed {len(d['removed'])} leftover(s) of this lane:")
        lines += [f"    {name}" for name in d["removed"]]
        lines += [f"  kept {k['name']}: {k['why']}" for k in d["kept"]]
    return "\n".join(lines)


def _text(out, a) -> str:
    if "lane_dir" in out.data:
        return _tmp_text(out, a)
    return _list_text(out, a) if "work" in out.data else _path_text(out, a)


def _call(repo, a, agent):
    if a.get("tmp") or a.get("clean"):  # --clean is a temp-folder action: it implies --tmp
        return _api().work_tmp(repo, agent=agent, clean=bool(a.get("clean")))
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
        description="A lane's or item's work dir, made if missing (default yours); all=true lists.",
        call=_call,
        payload=(
            "name",
            "path",
            "created",
            "bytes",
            "cap",
            "work",
            "more",
            "lane",
            "lane_dir",
            "root",
            "files",
            "truncated",
            "over",
            "top",
            "system",
            "removed",
            "kept",
        ),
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
            Param(
                "tmp",
                type="boolean",
                help="Temp folder.",
                cli_help="report this lane's temporary folder and its size against [tmp].max_bytes",
                default=False,
            ),
            Param(
                "clean",
                type="boolean",
                help="Purge.",
                cli_help="with --tmp: first remove this lane's leftovers (dead pytest runs, ci scratch trees whose owner is gone)",
                default=False,
            ),
        ),
    ),
    Command(
        path=("work", "tmp"),
        summary="where this lane's temporary data lives and how much it holds",
        reason="the same report is `ddflow_session action=work tmp=true` over MCP",
        call=lambda repo, a, agent: _api().work_tmp(repo, agent=agent, clean=bool(a.get("clean"))),
        payload=(
            "lane",
            "lane_dir",
            "root",
            "bytes",
            "files",
            "truncated",
            "cap",
            "over",
            "top",
            "system",
            "removed",
            "kept",
        ),
        render=_tmp_text,
        params=(
            Param(
                "clean",
                type="boolean",
                help="Remove this lane's own leftovers first.",
                cli_help="first remove this lane's leftovers: pytest runs no live process owns, ci scratch trees whose owner is gone",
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
