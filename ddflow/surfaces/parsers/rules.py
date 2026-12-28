"""`ddflow` subcommands: project rules, verify, ci and onboard.

Registered by `cli.build_parser`, in the order `ddflow --help` lists them."""

from __future__ import annotations

import argparse

from ...core.cli_words import ONBOARD_STAGES
from .. import cliexec
from ..commands import cmd_ci, cmd_onboard, cmd_verify
from ..declared.export import BY_TOOL as _EXPORT_BY_TOOL
from ..declared.review import BY_TOOL as _REVIEW_BY_TOOL
from ..declared.rules import BY_TOOL, COMMANDS
from ..registry import add_commands


def _add_onboard_parser(sub: argparse._SubParsersAction) -> None:
    ob = sub.add_parser(
        "onboard",
        help="run an onboarding stage: one report, propose by default "
        "(status|preflight|legacy|memory|test-gate|verify|harness)",
    )
    ob.add_argument(
        "stage",
        nargs="?",
        default="status",
        choices=list(ONBOARD_STAGES),
        help="which stage (default status: the standing drift report)",
    )
    ob.add_argument(
        "--apply",
        action="store_true",
        help="act on the stage's proposal (preflight/legacy/memory/harness)",
    )
    ob.add_argument(
        "--accept",
        action="append",
        default=[],
        metavar="NAME",
        help="approve one named item (repeatable); without it, apply acts on everything "
        "the report marked safe",
    )
    ob.set_defaults(fn=cmd_onboard)


def register(s: argparse._SubParsersAction) -> None:
    """Add the rules subcommands to `s`, the root `ddflow` subparsers."""
    add_commands(
        s,
        COMMANDS,
        groups={"rule": "project rules: add, edit, list, search, show, remove"},
        executor=cliexec.handler,
    )
    # `ddflow rule` alone lists them.
    ru = s.choices["rule"]
    next(a for a in ru._actions if isinstance(a, argparse._SubParsersAction)).required = False
    ru.set_defaults(
        fn=cliexec.handler(BY_TOOL["ddflow_rule_list"]), rule_cmd="list", tag="", scope=""
    )

    add_commands(s, [_REVIEW_BY_TOOL["ddflow_verify"]], handlers={("verify",): cmd_verify})
    add_commands(s, [_EXPORT_BY_TOOL["ddflow_ci"]], handlers={("ci",): cmd_ci})
    _add_onboard_parser(s)
