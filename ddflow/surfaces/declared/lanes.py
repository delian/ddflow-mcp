"""The `lanes` command, declared once: the lane ledger, a lane's brief and the advisor.

`surfaces/parsers/lanes.py` registers the command-line half and `surfaces/tools/__init__.py`
takes the MCP entry (D-unify 4). Read-only by construction except `view=approve`, a person's
act that records a lane-template or plugin approval and spawns no process, kills nothing and starts no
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


def _park_args(a) -> tuple[str, str]:
    """``(reason, restore)`` of a park or discard: the command line's `--reason` and `--restore`,
    or an MCP caller's `text` (``restore=KIND[:TARGET] <reason>``)."""
    if a.get("view") not in ("park", "discard"):
        return "", ""
    restore, reason = _api().split_park_text(a.get("text") or "")
    return a.get("reason") or reason, a.get("restore") or restore


def _why(a) -> str:
    """The reason of a park or discard, or the note of an approve (`--reason`; MCP: `text`)."""
    if a.get("view") == "approve":
        return a.get("reason") or a.get("text") or ""
    return _park_args(a)[0]


def _owner(repo, a, agent):
    """`lanes owners` and `lanes adopt` (RS-owner-epoch) answer for themselves."""
    if a.get("view") == "owners":
        return _api().lanes_owners(repo, agent=agent, show_all=bool(a.get("all")))
    return _api().lanes_adopt(repo, a.get("lane") or "", epoch=a.get("epoch"), agent=agent)


COMMANDS: tuple[Command, ...] = (
    Command(
        path=("lanes",),
        summary="the lane ledger: each agent's state; `lanes brief <lane>`, `lanes advise`, `lanes lead`",
        tool="ddflow_lanes",
        description=(
            "Lane ledger: harness, model, item, heartbeat and state "
            "(working, stale, waiting-on-glob naming the holder, idle-with-ready-work, "
            "stopped, gone). A free lane silent past [lanes].ghost_after_s is only "
            "counted (all=true lists it). view=brief + lane: that lane's "
            "first prompt. view=advise: moves. view=lead: each lane's ETA and your pending "
            "asks. view=directive: record a lane's launch prompt for `ddflow handoff` RESUME. "
            "view=log + lane: what a launched lane was told and said. "
            "view=pty + lane: a pty lane's state; text sends to it, kind=stop|redraw. "
            "view=owners: mine, peers, orphans by control session. view=adopt + lane + epoch: take an orphan (fenced). "
            "view=parked: parked work; view=park|discard + lane=item (+ text: [restore=item:ID|glob:G|time:T|free] why). "
            "Starts no agent. Exit 2: nothing to show."
        ),
        call=lambda repo, a, agent: (
            _owner(repo, a, agent)
            if a.get("view") in ("owners", "adopt")
            else _api().lane_assign(
                repo,
                a.get("lane") or "",
                a.get("text") or "",
                handle=a.get("agent_id") or "",
                agent=agent,
            )
            if a.get("view") == "assign"
            else _api().lanes(
                repo,
                view="coordinator" if a.get("coordinator") else (a.get("view") or "state"),
                lane=_target(a),
                agent=agent,
                show_all=bool(a.get("all")),
                pty={
                    "text": a.get("text") or "",
                    "kind": a.get("kind") or "",
                    "cmd": a.get("cmd") or "",
                    "attach": bool(a.get("attach")),
                    "tail": a.get("tail"),
                    "max_tokens": a.get("max_tokens"),
                }
                if a.get("view") == "pty"
                else None,
                reason=_why(a),
                approval=a.get("approval") or "",
                restore=_park_args(a)[1],
                iolog={
                    "tail": a.get("tail"),
                    "since": a.get("since"),
                    "kind": a.get("kind") or "",
                    "grep": a.get("text") or "",
                    "max_tokens": a.get("max_tokens"),
                    "check": bool(a.get("check")),
                }
                if a.get("view") == "log"
                else None,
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
            "log",
            "parked",
        ),
        render=_text,
        params=(
            Param(
                "view",
                help="state (default), brief, advise, lead, fleet, resume, ended, owners, adopt, log, pty or approve <template>.",
                cli_help="state (default), brief <lane>, advise, lead, fleet, resume [<lane>] (no lane: the RESUME LANES plan), ended, owners, adopt <lane>, log <lane>, pty <lane>, parked, park <item>, discard <item> or approve <template> (auth:<harness> / revoke-auth:<harness>: login pass-through; plugin:<harness> / revoke-plugin:<harness>: current plugin bytes)",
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
                    "assign",
                    "log",
                    "pty",
                    "parked",
                    "park",
                    "discard",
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
                "approval",
                help="approve: 'request', then the answered id.",
                cli_help="with approve, an agent: 'request' files an operator approval request (the operator answers in chat), then the approval id; a person passes none",
                default=None,
            ),
            Param(
                "coordinator",
                type="boolean",
                help="Coordinator screen: suites, lease holders, pending approvals, ready work; with item, its blocked-by chain.",
                cli_help="the coordinator's screen: suites, lease holders, pending approvals, ready work per phase",
            ),
            Param(
                "all",
                type="boolean",
                help="List every lane, ghosts too, past [output].max_rows.",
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
                help="Directive prompt, log filter, or assign's ordered item ids.",
                cli_help="directive prompt, log filter, or ordered item ids for assign",
                additional_flags=("--items",),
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
                help="Harness handle for directive or assign.",
                cli_help="harness handle for directive or assign",
                additional_flags=("--handle",),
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
                help="With adopt: epoch seen in owners (fails if moved).",
                cli_help="with adopt: the lane's epoch you saw in `lanes owners` (the swap fails if it moved; 0 = no owner yet)",
                default=None,
            ),
            Param(
                "tail",
                type="integer",
                help="With log: last N frames.",
                cli_help="with log: how many of the newest frames to show ([lane_io] tail)",
                default=None,
            ),
            Param(
                "since",
                type="integer",
                help="",
                cli_help="with log: only frames after this sequence number",
                cli_only=True,
                default=None,
            ),
            Param(
                "kind",
                help="log: in,out,meta,..; pty: stop,redraw",
                cli_help="with log: only these directions or kinds (comma list: in, out, meta, stdout, stderr, prompt, start, exit, marker, truncated, pty); with pty: status, send, stop or redraw",
                default="",
            ),
            Param(
                "max_tokens",
                type="integer",
                help="",
                cli_help="with log: most tokens to render ([lane_io] max_tokens)",
                cli_only=True,
                default=None,
            ),
            Param(
                "check",
                type="boolean",
                help="With log: verify the chain.",
                cli_help="with log: walk the whole hash chain and the anchors in the event log, and say what breaks",
                default=False,
            ),
            Param(
                "reason",
                help="",
                cli_help="with park or discard: why (recorded; a discard needs one); with approve: a note recorded with the approval",
                cli_only=True,
                default="",
            ),
            Param(
                "restore",
                help="",
                cli_help="with park: what restores it: operator (default), free, item:ID, glob:GLOB or time:ISO",
                cli_only=True,
                default="",
            ),
            Param(
                "cmd",
                help="",
                cli_help="with pty: start a pty supervisor running this command (split into an argv, never run by a shell)",
                cli_only=True,
                default="",
            ),
            Param(
                "attach",
                type="boolean",
                help="",
                cli_help="with pty: an interactive session on this terminal (detach with [pty_sup] detach_key, Ctrl-backslash)",
                cli_only=True,
                default=False,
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
            "--cmd": "starting a lane process is a person's act at a shell: an MCP caller only reads, sends and stops",
            "--attach": "an interactive terminal session cannot be an MCP call",
            "--reason": "an MCP caller passes the reason as `text`",
            "--restore": "an MCP caller starts `text` with restore=KIND[:TARGET]",
            "--since": "an MCP caller bounds a log read with tail, kind and text, which keeps the tool list short",
            "--max-tokens": "the size cap of a log read is the [lane_io] max_tokens knob on MCP, which keeps the tool list short",
        },
    ),
)

BY_TOOL = by_tool(COMMANDS)
