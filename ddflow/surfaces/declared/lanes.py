"""The `lanes` command, declared once: the lane ledger, a lane's brief and the advisor.

`surfaces/parsers/lanes.py` registers the command-line half and `surfaces/tools/__init__.py`
takes the MCP entry (D-unify 4). Read-only by construction except `view=approve`, a person's
act that records a lane-template approval and spawns no process, kills nothing and starts no
daemon (D-sched-no-daemon). Acting on a lane (starting, resuming) is a different command
(P-agent-parity.launcher).
"""

from __future__ import annotations

from ..registry import Command, Param, by_tool
from ..tools._common import _api


def _text(out, a) -> str:
    """The human form is built by the api (`text`; a brief is its own text), shared by both."""
    return out.data["text"] or out.data["brief"].rstrip("\n")


def _target(a) -> str:
    """The lane a view names; with the coordinator screen, `--item` (else the positional)."""
    if a.get("coordinator") or a.get("view") == "coordinator":
        return a.get("item") or a.get("lane") or ""
    return a.get("lane") or ""


def _owner(repo, a, agent):
    """`lanes owners` and `lanes adopt` (RS-owner-epoch) answer for themselves."""
    from ...api import lanes_owner as LO

    if a.get("view") == "owners":
        return LO.lanes_owners(repo, agent=agent, show_all=bool(a.get("all")))
    return LO.lanes_adopt(repo, a.get("lane") or "", epoch=a.get("epoch"), agent=agent)


COMMANDS: tuple[Command, ...] = (
    Command(
        path=("lanes",),
        summary="the lane ledger: each agent's state; `lanes brief <lane>`, `lanes advise`, `lanes lead`",
        tool="ddflow_lanes",
        description=(
            "Agent lanes from the log, read-only: harness, model, item, heartbeat and state "
            "(working, stale, waiting-on-glob naming the holder, idle-with-ready-work, "
            "stopped, gone). A free lane with no event or heartbeat past [lanes].ghost_after_s is left out and "
            "counted in a footer (all=true lists it). view=brief + lane: that lane's whole "
            "first prompt. view=advise: concrete moves. view=lead: states with each lane's honest ETA and your pending "
            "asks. view=directive: record a lane's launch prompt for `ddflow handoff` RESUME. "
            "view=owners: lanes by owning control session (mine, peers, orphans). view=adopt + lane + epoch: take an orphan (compare-and-swap; the old owner is fenced). "
            "Never starts or stops an agent. Exit 2: nothing to show."
        ),
        call=lambda repo, a, agent: (
            _owner(repo, a, agent)
            if a.get("view") in ("owners", "adopt")
            else _api().lanes(
                repo,
                view="coordinator" if a.get("coordinator") else (a.get("view") or "state"),
                lane=_target(a),
                agent=agent,
                show_all=bool(a.get("all")),
                directive={
                    "text": a.get("text") or "",
                    "text_file": a.get("text_file") or "",
                    "item": a.get("item") or "",
                    "agent_id": a.get("agent_id") or "",
                    "brief": a.get("brief_path") or "",
                }
                if a.get("view") == "directive"
                else None,
            )
        ),
        payload=(
            "view",
            "now",
            "lanes",
            "gone",
            "more",
            "lane",
            "brief",
            "moves",
            "limit",
            "text",
            "fleet",
            "fleet_total",
            "resume",
            "coordinator",
            "ended",
            "owners",
            "owner",
        ),
        render=_text,
        params=(
            Param(
                "view",
                help="state (default), brief, advise, lead (ETA, your pending asks), fleet (every agent seen), resume (resume lane), ended (how launched lanes ended), owners (mine, peers, orphans), adopt <lane> or approve <template>.",
                cli_help="state (default), brief <lane>, advise, lead, fleet, resume <lane>, ended, owners, adopt <lane> or approve <template>",
                positional=True,
                nargs="?",
                choices=(
                    "state",
                    "brief",
                    "advise",
                    "fleet",
                    "resume",
                    "lead",
                    "approve",
                    "coordinator",
                    "ended",
                    "directive",
                    "owners",
                    "adopt",
                ),
                default=None,
            ),
            Param(
                "lane",
                help="Lane name (or a unique part); with view=brief, resume or approve.",
                cli_help="with brief, resume or approve: the lane name (for approve, the template name), or a unique part of it",
                positional=True,
                nargs="?",
                default=None,
            ),
            Param(
                "coordinator",
                type="boolean",
                help="The coordinator's screen: running suites, lease holders (idle ones flagged), pending approvals, ready work per phase and, with item, a blocked-by chain.",
                cli_help="the coordinator's screen: suites, lease holders, pending approvals, ready work per phase",
            ),
            Param(
                "all",
                type="boolean",
                help="List every lane: the ghosts too (no event or heartbeat for [lanes].ghost_after_s), and past the [output].max_rows cap (unless [output].allow_full is false).",
                cli_help="list the gone lanes too and lift the row cap ([output].max_rows)",
                default=False,
            ),
            Param(
                "item",
                help="With coordinator: an item whose blocked-by chain to show.",
                cli_help="with --coordinator: an item whose blocked-by chain to show; with directive: the lane's item",
                default="",
            ),
            Param(
                "text",
                help="With directive: the lane's launch prompt.",
                cli_help="with directive: the prompt the lane was given",
                default="",
            ),
            Param(
                "text_file",
                help="",
                cli_help="with directive: read the prompt from this file instead of --text",
                cli_only=True,
                default="",
            ),
            Param(
                "agent_id",
                help="With directive: harness agent id.",
                cli_help="with directive: the harness agent id of the launched lane",
                default="",
            ),
            Param(
                "brief_path",
                help="With directive: brief file path.",
                cli_help="with directive: where the lane's brief file is kept",
                default="",
            ),
            Param(
                "epoch",
                type="integer",
                help="With adopt: the epoch seen in owners; the swap fails if it moved.",
                cli_help="with adopt: the lane's epoch you saw in `lanes owners` (the swap fails if it moved; 0 = no owner yet)",
                default=None,
            ),
            Param(
                "watch",
                type="boolean",
                help="",
                cli_help="redraw when the log changes or every [lanes] watch_interval_s",
                cli_only=True,
            ),
        ),
        flag_exempt={
            "--watch": "a blocking redraw loop: an MCP call answers once",
            "--text-file": "an MCP caller passes the prompt itself as `text`",
        },
    ),
)

BY_TOOL = by_tool(COMMANDS)
