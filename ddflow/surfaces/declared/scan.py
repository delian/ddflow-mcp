"""The `scan` command: the personal-data and payment-data scan (PD-commit-scan), declared once.

CLI: ``ddflow scan [PATH ...] [--staged | --range A..B] [--detectors GROUPS]``. MCP: ONE action
on the existing ``ddflow_view`` family (no new always-listed tool), scanning the staged change,
or ``diff`` as a base (``BASE..HEAD``), with ``kind`` naming detector groups: it reuses
arguments the family already lists, so the session-start budget pays only for the action name.
"""

from __future__ import annotations

import importlib

from ..registry import CliPolicy, Command, Param, by_tool

PAYLOAD = ("status", "findings", "total", "blocking", "text")


def _call(repo, a, agent):
    # by name: the MCP tool table imports this module, and the api must not load with it
    scan = importlib.import_module("ddflow.api.pii_scan").scan
    span = a.get("diff") or ""  # `A..B`, or a bare base meaning BASE..HEAD
    return scan(
        repo,
        paths=list(a.get("paths") or []),
        staged=bool(a.get("staged")),
        commits=span if ".." in span or not span else f"{span}..HEAD",
        detectors=a.get("kind") or "",
        agent=agent,
    )


COMMANDS: tuple[Command, ...] = (
    Command(
        path=("scan",),
        summary="personal-data and payment-card scan: staged change, a range, or files (masked findings)",
        tool="ddflow_scan",
        family="ddflow_view",
        action="scan",
        tier="all",
        help_group="view",
        description=(
            "Scan for personal data and payment data (cards with Luhn and issuer checks, IBANs, "
            "national ids with checksums, emails and phones) in the staged change, or BASE..HEAD "
            "with diff. Findings show a mask only, never the value; emails and phones warn."
        ),
        call=_call,
        payload=PAYLOAD,
        wire_shape=((["scan"], {})),
        render=lambda out, a: out.data.get("text") or out.reason,
        cli=CliPolicy(shown=None),
        params=(
            Param(
                "paths",
                positional=True,
                nargs="*",
                cli_only=True,
                default=None,
                cli_help="files to scan (default: the staged change)",
            ),
            Param(
                "staged",
                type="boolean",
                cli_only=True,
                cli_help="scan the staged change (the default)",
            ),
            Param(
                "diff",
                flag="--range",
                default="",
                help="Base: scan BASE..HEAD.",
                cli_help="scan what A..B adds (a bare BASE means BASE..HEAD)",
            ),
            Param(
                "kind",
                flag="--detectors",
                default="",
                help="Detector groups.",
                cli_help="detector groups, comma-separated: card, iban, national_id, contact",
            ),
        ),
        flag_exempt={
            "--staged": "the staged change is the default: the MCP action scans it when diff is empty",
            "--range": "reached over MCP as `diff` (the family already lists it; no new argument)",
            "--detectors": "reached over MCP as `kind` (the family already lists it; no new argument)",
        },
    ),
)

BY_TOOL = by_tool(COMMANDS)
