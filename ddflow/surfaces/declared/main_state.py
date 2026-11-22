"""`ddflow main`: is main green, red or unknown, and why (DX-main-red-state).

Declared once as an ACTION of the existing `ddflow_view` tool (no new always-listed MCP tool);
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
        tool="ddflow_main",
        family="ddflow_view",
        action="main",
        tier="all",
        help_group="Reading the queue",
        description=(
            "State of the primary branch: green, red or unknown (exit 0, 1, 2), from the "
            "whole-suite records and the post-merge checks. run=true (CLI --file) files the bug of a red "
            "record."
        ),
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
        flag_exempt={"--file": "the CLI spelling of the run parameter (run=true over MCP)"},
        params=(
            Param(
                "run",
                type="boolean",
                flag="--file",
                help="Correct per mode.",
                cli_help="File the bug of a red whole-suite record (once while it is open).",
            ),
            Param("full", type="boolean", help="List every failing id."),
        ),
    ),
)
