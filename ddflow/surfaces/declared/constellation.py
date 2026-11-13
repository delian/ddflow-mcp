"""The `constellation` command, declared once: the manifest of sibling projects (CN-manifest).

`surfaces/parsers/by_convention.py` takes the CLI half and the MCP entry is an action of the
`ddflow_admin` family (no tool of its own: the tools list is paid for in every session).
Writes only the committed manifest and the record log; reads no sibling.
"""

from __future__ import annotations

from importlib import import_module

from ...core import constellation as CC
from ..registry import Command, Param, by_tool

VERBS = ("list", "add", "edit", "remove", "history", "sync")


def _call(repo, a, agent):
    return import_module("ddflow.api.constellation").constellation(
        repo,
        verb=a.get("verb") or "list",
        agent=agent,
        **{
            k: a.get(k)
            for k in ("name", "constellation", "remote", "role", "trust", "notes", "reason")
        },
    )


def _line(r) -> str:
    drift = "" if r.get("recorded", True) else "  (not in the log: sync)"
    return f"{r['id']:<28} {r['role']:<9} {r['trust']:<9} {r['remote']}{drift}"


def _text(out, a) -> str | None:
    data = out.data
    if "rows" in data:
        rows = [_line(r) for r in data["rows"]] or [
            "no members; `ddflow constellation add NAME --remote URL --role ROLE`"
        ]
        if data.get("out_of_step"):
            rows.append(
                f"out of step with the log: {', '.join(data['out_of_step'])} (run `ddflow constellation sync`)"
            )
        return "\n".join(rows)
    if "entries" in data:
        return "\n".join(
            f"{e['at']}  {e['event']:<12} {e['by']}"
            + (f"  {e['reason']}" if e.get("reason") else "")
            for e in data["entries"]
        )
    if "recorded" in data:
        keys = ("recorded", "updated", "restored", "conflicts", "unrestorable")
        lines = [f"{k} {', '.join(data[k]) or '-'}" for k in keys if data.get(k) or k in keys[:3]]
        if data.get("conflicts") or data.get("unrestorable"):
            lines.append(
                "conflicts: retired in the log, still in the file; unrestorable: only in the log "
                "with a remote it redacted. `ddflow constellation remove` or `add` it again."
            )
        return "; ".join(lines)
    return out.reason or None


COMMANDS: tuple[Command, ...] = (
    Command(
        path=("constellation",),
        summary="the manifest of sibling projects: list, add, edit, remove, history, sync",
        tool="ddflow_constellation",
        family="ddflow_admin",
        action="constellation",
        wire_shape=(["constellation", "list"], {"verb": "list"}),
        tier="all",
        help_group="Setting up",
        description=(
            "Manifest of sibling projects (.ddflow/constellation.toml): verb list, add, edit, remove, "
            "history, sync. A member has name, remote, role and trust."
        ),
        call=_call,
        payload=(
            "rows",
            "total",
            "out_of_step",
            "member",
            "id",
            "entries",
            "recorded",
            "updated",
            "restored",
            "conflicts",
            "unrestorable",
            "reason",
        ),
        render=_text,
        params=(
            Param(
                "verb",
                help="list add edit remove history sync.",
                positional=True,
                choices=VERBS,
                nargs="?",
                default="list",
                cli_help="One of " + ", ".join(VERBS) + ".",
            ),
            Param("name", help="Member name.", positional=True, nargs="?"),
            Param("remote", help="Its repository (no credential)."),
            Param("role", help="provider consumer both spec-only.", choices=CC.ROLES),
            Param("trust", help="own org external (default external).", choices=CC.TRUSTS),
            Param("constellation", help="Constellation (default: the knob)."),
            Param("notes", help="Free text."),
            Param("reason", help="remove: why."),
        ),
    ),
)

BY_TOOL = by_tool(COMMANDS)
