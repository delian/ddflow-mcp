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
            repo,
            a["id"],
            note=a.get("note", "") or "",
            agent=agent,
            called_from=called_from,
            next_step=a.get("next", "") or "",
        ),
        payload=(
            "id",
            "paused",
            "sha",
            "branch",
            "worktree",
            "committed",
            "uncommitted",
            "committed_count",
            "uncommitted_count",
            "not_committed",
            "next",
            "owed",
            "continuation",
            "woke",
            "wake",
        ),
        render=L.pause_text,
        cli=CliPolicy(shown=(OK, NOTHING)),
        wants_called_from=True,
        params=(
            Param("id", help="Item id.", cli_help="", positional=True),
            Param(
                "note",
                help="Where you stopped and the next step: what the next agent starts from.",
                cli_help="where you stopped and the next step (required)",
            ),
            Param(
                "next",
                help="The next step for whoever resumes; left out, one is generated from the "
                "item's gate state.",
                cli_help="the next step for whoever resumes (default: generated from the gates)",
            ),
        ),
    ),
    Command(
        path=("stop",),
        summary="leave: pause everything you hold, its work saved; lands nothing",
        tool="ddflow_stop",
        tier="standard",
        help_group="Doing the work",
        family="ddflow_lease",
        action="stop",
        description="Run before ending for ANY reason: tokens running out, compaction, end of "
        "turn, a person's stop. Every item you hold is paused, its work committed or, if the "
        "commit was refused, left in the tree and said so; each row names what it owes. "
        "Nothing is merged, completed, forced or pushed: `ddflow_merge` lands work. "
        "A contested item stays as it is, "
        "named under `left` (exit 3: `ddflow resolve` it). Exit 2: you hold nothing.",
        call=lambda repo, a, agent, called_from=None: _api().lifecycle.stop(
            repo,
            note=a.get("note", "") or "",
            auto=bool(a.get("auto")),
            agent=agent,
            called_from=called_from,
        ),
        payload=("actions", "completed", "parked", "paused", "left", "lost"),
        render=L.stop_text,
        cli=CliPolicy(shown=(OK, NOTHING)),
        wants_called_from=True,
        params=(
            Param(
                "note",
                help="Where you stopped: the note on every item this pauses.",
                cli_help="where you stopped: the note on every item this pauses",
            ),
            Param(
                "auto",
                type="boolean",
                help="Unattended, from a harness hook: same pause, a fixed note.",
                cli_help="unattended, from a harness hook: the same pause, with a fixed note",
            ),
        ),
    ),
)
