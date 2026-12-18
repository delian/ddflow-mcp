"""`ddflow` subcommands: replay, recover, progress, loops, cleanup, doctor, rebuild, render, board, show.

Registered by `cli.build_parser`, in the order `ddflow --help` lists them."""

from __future__ import annotations

import argparse
import dataclasses

from .. import cliexec
from ..commands.operations import cmd_cleanup
from ..commands.reporting import (
    cmd_board,
    cmd_doctor,
    cmd_render,
    cmd_replay,
    cmd_show,
    render_rebuild,
)
from ..commands.reporting import (
    render_recover as _render_recover,
)
from ..declared.reporting import COMMANDS
from ..declared.setup import BY_TOOL as SETUP_BY_TOOL
from ..registry import add_commands


def render_recover(out, a) -> str:
    """`recover`'s prose. The plan (`--all --plan`) is rendered here; the plain sweep
    keeps the handler's prose word for word (the uc-surface tests pin it)."""
    if out.data.get("adopted"):  # one lease taken over: the claim's own answer
        return f"adopted {out.data['adopted']}: worktree {out.data.get('worktree') or '-'}"
    text = _render_plan(out) if out.data.get("_render", {}).get("plan") else _render_recover(out, a)
    skipped = out.data.get("skipped") or []
    if not skipped:
        return text
    lines = [f"Skipped, not your lane ({len(skipped)}):"]
    lines += [f"  {r['item']}: {r['note']}" for r in skipped]
    return "\n".join([text, *lines]) if text else "\n".join(lines)


def _render_plan(out) -> str:
    actions = out.data["_render"]["actions"]
    total = out.data.get("count", len(actions))  # the plan's size: `actions` may be one page
    note = out.data.get("_footer")  # a page past the end has rows to name, just not here
    if not actions and not note and not out.data.get("paused"):
        return ""
    lines = []
    if not actions and not note:
        # A paused-but-empty plan must say so: the operator cannot tell the brake is
        # on from silence.
        lines.append(
            "recovery plan: nothing to action. PAUSED: the kill switch is on -- "
            "`ddflow recover --all --apply` refuses."
        )
        return "\n".join(lines)
    if out.data.get("paused"):
        lines.append(
            f"recovery plan: {total} action(s). PAUSED: the kill switch is on, so "
            "`ddflow recover --all --apply` refuses and nothing will run.\n"
        )
    else:
        lines.append(f"recovery plan: {total} action(s).\n")
    for a in actions:
        lines.append(f"  [{a.cls.upper():9}] {a.item}  attempts {a.attempts}")
        lines.append(f"       {a.reason}")
        lines.append(f"       {a.command}")
    lines.append("")
    if not out.data.get("paused"):
        lines.append(
            "Nothing here runs PROPOSE or OPERATOR: `ddflow recover --all --apply` performs "
            "only SAFE_AUTO."
        )
    if note:
        lines.append(note)
    return "\n".join(lines)


def register(s: argparse._SubParsersAction) -> None:
    """Add the reporting subcommands to `s`, the root `ddflow` subparsers."""
    # Handlers that live in `cli.py`; imported at call time, when `cli` is loaded.
    from ..cli_commands import cmd_loops, cmd_progress

    HANDLERS = {
        ("replay",): cmd_replay,
        ("progress",): cmd_progress,
        ("loops",): cmd_loops,
        ("cleanup",): cmd_cleanup,
        ("render",): cmd_render,
        ("board",): cmd_board,
        ("show",): cmd_show,
    }

    by = {c.path: c for c in COMMANDS}
    # The prose is rendered here, not in the declaration: `declared/` is imported by the MCP
    # engine, which must import without the view layer's template engine.
    for path, render in ((("recover",), render_recover), (("rebuild",), render_rebuild)):
        by[path] = dataclasses.replace(by[path], render=render)
    add_commands(
        s,
        [by[("replay",)], by[("recover",)], by[("progress",)], by[("loops",)]],
        handlers=HANDLERS,
        executor=cliexec.handler,
    )
    add_commands(s, [by[("cleanup",)]], handlers=HANDLERS)

    add_commands(s, [SETUP_BY_TOOL["ddflow_doctor"]], handlers={("doctor",): cmd_doctor})
    add_commands(
        s,
        [by[("rebuild",)], by[("render",)], by[("board",)], by[("show",)]],
        handlers=HANDLERS,
        executor=cliexec.handler,
    )
