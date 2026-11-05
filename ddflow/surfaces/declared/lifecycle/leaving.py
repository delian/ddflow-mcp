"""How an agent leaves: pause (one item) and stop (everything it holds)."""

from __future__ import annotations

from ._shared import NOTHING, OK, CliPolicy, Command, L, Param, _api

COMMANDS: tuple[Command, ...] = (
    Command(
        path=("pause",),
        summary="step away from an item you hold: commit the work, leave a note, give it back",
        tool="ddflow_pause",
        tier="standard",
        help_group="Doing the work",
        family="ddflow_lease",
        action="pause",
        description="Step away from an item you hold without finishing it: uncommitted work is "
        "committed on its branch (never discarded), the note is shown first to the next "
        "agent, the tree and branch are kept and the lease is released, so the item is OPEN "
        "and not RUNNING. Nothing is pushed. To leave altogether, use `ddflow_stop`.",
        call=lambda repo, a, agent, called_from=None: _api().lifecycle.pause(
            repo, a["id"], note=a.get("note", "") or "", agent=agent, called_from=called_from
        ),
        payload=(
            "paused",
            "sha",
            "branch",
            "worktree",
            "committed",
            "uncommitted",
            "not_committed",
            "woke",
            "wake",
        ),
        render=L.pause_text,
        wire_shape=(["pause", "x", "--note", "n"], {"id": "x", "note": "n"}),
        cli=CliPolicy(shown=(OK, NOTHING)),
        wants_called_from=True,
        params=(
            Param("id", help="Item id.", cli_help="", positional=True),
            Param(
                "note",
                help="Where you stopped and the next step: what the next agent starts from.",
                cli_help="where you stopped and the next step (required)",
            ),
        ),
    ),
    Command(
        path=("stop",),
        summary="leave: finish what the gates allow, pause the rest, leave no item RUNNING",
        tool="ddflow_stop",
        tier="standard",
        help_group="Doing the work",
        family="ddflow_lease",
        action="stop",
        description="Run before ending for ANY reason: tokens running out, compaction, end of "
        "turn, a person's stop. For every item you hold: finished work (every gate settled, "
        "no blocker) is merged and completed, everything else is paused with its work "
        "committed. Nothing is forced and nothing is pushed. Exit 2: you hold nothing.",
        call=lambda repo, a, agent, called_from=None: _api().lifecycle.stop(
            repo,
            note=a.get("note", "") or "",
            model=a.get("model", "") or "",
            auto=bool(a.get("auto")),
            agent=agent,
            called_from=called_from,
        ),
        payload=("actions", "completed", "parked", "paused", "left"),
        render=L.stop_text,
        wire_shape=(["stop"], {}),
        cli=CliPolicy(shown=(OK, NOTHING)),
        wants_called_from=True,
        params=(
            Param(
                "note",
                help="Where you stopped: the note on every item this pauses.",
                cli_help="where you stopped: the note on every item this pauses",
            ),
            Param("model", help="The AUTHOR's model, for reviewer independence.", cli_help=""),
            Param(
                "auto",
                type="boolean",
                help="Unattended, from a harness hook: pause everything, land nothing.",
                cli_help="unattended, from a harness hook: pause everything, land nothing",
            ),
        ),
    ),
)
