"""`ddflow main`: is main green, red or unknown, and why (DX-main-red-state).

CLI-only, served over MCP by `ddflow_view action=status` (its `main` object): no tool entry, so the
session-start cost (`tools/list`) does not grow;
the work is `api/main_state.py`, the state `services/mainwatch.py`.
"""

from __future__ import annotations

import importlib

from ...core import outcome as O
from ..registry import CliPolicy, Command, Param


def _call(repo, args, agent):
    return importlib.import_module("ddflow.api.main_state").report(repo, args, agent)


def _text(out, a) -> str:
    return importlib.import_module("ddflow.api.main_state").text(out, a)


COMMANDS: tuple[Command, ...] = (
    Command(
        path=("main",),
        summary="is main green, red or unknown: the last verified sha, failing tests (known red / new), owner and fix task",
        reason="ddflow_view action=status carries main's state (`main`); the bug filing and the id lists are CLI and the post-merge check",
        via=("ddflow_view", "status"),
        wire_shape=((["main"], {})),
        call=_call,
        payload=(
            "state",
            "head",
            "verified",
            "evidence",
            "record",
            "behind",
            "reference",
            "new",
            "known_red",
            "checks",
            "bugs",
            "fix_tasks",
            "owner",
            "suspects",
            "since",
            "why",
            "line",
            "filed",
        ),
        render=_text,
        cli=CliPolicy(shown=(O.OK, O.FAIL, O.NOTHING)),
        params=(
            Param(
                "file",
                type="boolean",
                cli_only=True,
                cli_help="File the bug of a red whole-suite record (once while it is open).",
            ),
            Param("full", type="boolean", cli_only=True, cli_help="List every failing id."),
        ),
    ),
)
