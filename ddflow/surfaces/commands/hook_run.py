"""`ddflow hooks run`: the reply a harness reads, and the pre-tool refusal that holds when the
command's own context cannot be built."""

from __future__ import annotations

import argparse
import sys
from collections.abc import Callable
from typing import Any, NoReturn

from ...api import setup as A
from ..context import where_called
from ..registry import parsed_path
from ..render import emit_json


def reply(harness: str, data: dict[str, Any], out: Callable[[str, Any], None] | None) -> int:
    """Print one `hooks run` answer and return its exit code.

    The reply goes to stdout shaped for the agent (Claude Code adds ANY stdout to the model's
    context; other agents insist on JSON), a diagnostic goes to stderr, which no agent treats as a
    decision, and the exit is 0: a hook that fails can block the very turn it observes. The one
    exception is a refusal under an exit-code dialect (`[hooks] deny = "exit2"`), which exits 2.
    ``out`` prints the `--json` body; None for the plain reply.
    """
    if out is not None:
        # The MCP twin's declared payload for `run` (`_HARNESS_PAYLOAD["run"]`), so the
        # two surfaces stay parity-shaped; non-json prints stdout, shaped for the agent.
        # `.get`: the defensive reads keep the exit-0 contract even if a `_run_hook`
        # path ever lacks result/dry_run.
        out(
            "",
            {
                "stdout": data["stdout"],
                "note": data["note"],
                "result": data.get("result"),
                "dry_run": bool(data.get("dry_run")),
            },
        )
    elif data["stdout"]:
        print(data["stdout"])
    if data["note"] and out is None:
        print(data["note"], file=sys.stderr)
    return A.refusal_exit(harness, data)


def refused_without_context(
    args: argparse.Namespace, cause: Exception, read_stdin: Callable[[], str]
) -> int | None:
    """The exit of a pre-tool call that a guard refuses although ``cause`` kept `Ctx` from being
    built (a token that is refused, an identity or a gate file that cannot be read): the
    command check needs none of them. None for any other command, and for a call no guard
    refuses: ``cause`` is then the answer, as for every command."""
    if parsed_path(args)[:1] != ("hooks",) or getattr(args, "hook_event", "") != "pre_tool":
        return None

    def nobody() -> NoReturn:
        raise cause

    out = A.hooks(
        where_called(args)[1],
        action="run",
        event="pre_tool",
        harness=args.harness,
        stdin=read_stdin(),
        dry_run=bool(getattr(args, "dry_run", False)),
        who=nobody,
    )
    if out.data.get("result") != "denied":
        return None
    json_out = (lambda _text, data: emit_json(data)) if getattr(args, "json", False) else None
    return reply(args.harness, out.data, json_out)
