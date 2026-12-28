"""The `agent-settings` command, declared once: a change of agent settings with the operator's
consent. CLI-only: as a tool it would cost every session some 200 tokens and take the start cost
over its ceiling (tests/test_session_start_budget.py), for a change made a few times a year. An
agent with edit tools and no shell has a way too, and the refusal of its edit names it: it writes
the new content to a file, and a person runs the command, which is the consent."""

from __future__ import annotations

import argparse
from importlib import import_module

from ..registry import Command, Param


def _call(repo, a, agent, called_from=None):
    return import_module("ddflow.api.agent_settings").write_agent_settings(
        repo,
        a["file"],
        a["source"],
        reason=a.get("reason", "") or "",
        approval=a.get("approval", "") or "",
        agent=agent,
        called_from=called_from,
    )


COMMANDS: tuple[Command, ...] = (
    Command(
        path=("agent-settings",),
        reason="CLI-only by design: as a tool it takes the session start cost over its ceiling for a rare change; an agent without a shell is told to have a person run it, which is the consent",
        summary="change a coding agent's settings file (hooks, MCP servers, permissions) with the operator's consent",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "The pre-tool hook refuses an agent's own edit of these files. Write the new content\n"
            "to another file and name it with --from: the operator sees the change and approves\n"
            "exactly that. A person's run writes at once. ddflow's own hooks and servers need none\n"
            "of this: `ddflow adopt` and `ddflow hooks install` put them right."
        ),
        call=_call,
        wants_called_from=True,
        payload=("file", "path"),
        render=lambda out, _args: f"wrote {out.data['path']}" if "path" in out.data else "",
        params=(
            Param(
                "file",
                positional=True,
                cli_help="the settings file: from the project's root, or ~/...",
            ),
            Param(
                "source",
                flag="--from",
                required=True,
                cli_help="a file that holds the whole new content",
            ),
            Param("reason", cli_help="why, shown to the operator with the change", default=""),
            Param(
                "approval",
                cli_help="an agent: 'request' files an operator approval; their approval id applies it",
                default="",
            ),
        ),
    ),
)
