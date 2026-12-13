"""`phase complete` -- the deliberate retire of a phase whose tasks are all settled.

The command is declared here, not in `queue.py`, to keep that file under the size cap: a
declared family is a module with a `COMMANDS` tuple, and `surfaces/parsers/queue.py` adds
it to the `phase` group the same way it adds `batch`'s.
"""

from __future__ import annotations

from ...core.outcome import OK
from ..registry import CliPolicy, Command, Param, by_tool
from ..tools._common import _api
from . import queue_cli as L

# B175's optional `release` is supplied through `mcp._OPTIONAL_KEYS_BY_COMMAND`
# without making this legacy object schema dynamic.
PHASE_COMPLETE_PAYLOAD = ("id", "evidence", "tasks", "done", "abandoned")


def phase_complete_body(out, _a):
    """CLI JSON keeps the B175 opt-in, independently of the static MCP schema declaration."""
    payload = PHASE_COMPLETE_PAYLOAD + (("release",) if "release" in out.data else ())
    return out.body(payload)


LIFT = Command(
    path=("phase", "lift"),
    summary="lift one need edge of a phase or task, audited (--undo restores it)",
    tool="ddflow_phase_lift",
    tier="all",
    family="ddflow_task",
    action="phase_lift",
    description="Remove ONE edge from an item's needs on purpose: a --reason is required, a "
    "decision and a `phase.need_lifted` event record it, and `doctor` lists every active "
    "lift. --undo puts the edge back. An edge listed in [phases].locked_needs (a "
    "company floor) is refused.",
    call=lambda repo, a, agent: _api().phase_lift(
        repo,
        a["id"],
        need=a.get("need", "") or a.get("needs", "") or "",
        reason=a.get("reason", "") or "",
        undo=bool(a.get("undo")),
        agent=agent,
    ),
    payload=("id", "need", "why", "undo", "decision"),
    cli=CliPolicy(shown=(OK,)),
    params=(
        Param("id", help="The phase (or task) holding the edge.", cli_help="", positional=True),
        # over MCP the edge is the family's existing `needs` property: no new schema bytes
        Param(
            "need", help="The need id whose edge to lift.", cli_help="", default="", cli_only=True
        ),
        Param("needs", help="The need id whose edge to lift.", default="", mcp_only=True),
        Param("reason", help="Why the edge is lifted (required).", cli_help="", default=""),
        Param(
            "undo",
            type="boolean",
            help="Undo the lift.",
            cli_help="restore the lifted edge",
        ),
    ),
    tool_order=("id", "needs", "reason", "undo"),
    flag_exempt={
        "--need": (
            "MCP carries the edge as the family's existing `needs` property: a property of "
            "its own would cost schema bytes in the lean tools list"
        )
    },
)

COMMANDS: tuple[Command, ...] = (
    Command(
        path=("phase", "complete"),
        summary="retire a phase whose every task is done or abandoned",
        tool="ddflow_phase_complete",
        tier="all",
        family="ddflow_task",
        action="phase_complete",
        description="Retire a phase this project worked whose every task is done or "
        "abandoned, for a person directly and for an agent only by an operator "
        "approval of exactly this settled state. Verifies no task under the phase is "
        "still open (it refuses, naming them), records `phase.completed` with the "
        "phase id, its item count and who completed it, and runs NO phase pipeline. "
        "Different from `phase close`, which is the door for work that predates "
        "ddflow (imported).",
        call=lambda repo, a, agent: _api().phase_complete(
            repo,
            a["id"],
            approval=a.get("approval", "") or "",
            agent=agent,
        ),
        payload=PHASE_COMPLETE_PAYLOAD,
        render=L.phase_complete_text,
        cli=CliPolicy(shown=(OK,), body=phase_complete_body),
        params=(
            Param("id", help="The phase to retire.", cli_help="", positional=True),
            Param(
                "approval",
                help="An agent's route: 'request' asks the operator, then the approval id they answered.",
                cli_help="an agent: 'request' files an approval request (the operator answers in chat), then the approval id; a person completes directly",
                default="",
            ),
        ),
        tool_order=("id", "approval"),
    ),
    LIFT,
)

BY_TOOL = by_tool(COMMANDS)
