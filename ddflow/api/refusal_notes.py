"""Note a refusal where it is answered, for the closing report (`services.refusals`).

The command line (`surfaces.cli_parser`), the MCP server (`surfaces.mcp._refusals`) and the edit
guard (`api.setup.hooks`) call this after the answer is settled. It is best effort: it changes no
answer and no exit code, and it writes only for an agent of an adopted project. A command that the
forbidden-commands hook refused is not noted again: that hook records it itself."""

from __future__ import annotations

import contextlib
import re
import shlex
from collections.abc import Callable
from importlib import import_module
from itertools import pairwise, takewhile
from pathlib import Path
from typing import Any

from ..config import Config
from ..core.clock import now_iso
from ..infra.fsio import repo_rel
from ..services import identity as ID
from ..services import refusals as RF
from ..services.redact_report import redactor
from ..services.refusals import FAILED, REFUSED
from ..services.session_note_report import SOFT_ERRORS

#: The most characters of a command and of a reason that are kept.
CHARS = 400
#: The commands with which a lane ends an item or itself.
ENDINGS = frozenset({"stop", "session end", "complete"})
#: A command with one of these words shows something: its exit 1 is the answer "no".
SHOWS = frozenset({"show", "list", "status", "search", "log", "why", "similar", "recall", "report"})
#: Options with which any command only looks.
LOOKS = frozenset({"--check", "--dry-run", "check=true", "dry_run=true"})
#: How a line begins that ddflow prints beside the reason of a refusal, never as one.
_ASIDE = re.compile(r"\s*(?:(?:NOTE|RECALL|ddflow: warning):|ddflow: waiting for the events lock)")
_FILED = re.compile(r"\bapproval Q\w+ requested for\b")

__all__ = [
    "CHARS",
    "ENDINGS",
    "FAILED",
    "REFUSED",
    "at_the_end",
    "edit",
    "keep",
    "note",
    "reason_in",
]


def keep(root: Path) -> None:
    """From the first command on in ``root``, no row means that nothing was refused."""
    RF.store(root).begin()


def at_the_end(root: Path, agent: str, command: str) -> str:
    """What to say after ``command`` went well: the ask about refusals that no record settles when it
    is one of `ENDINGS`, else "". Loaded only then: every command starts through this module. A
    courtesy: whatever goes wrong with it, the command went well."""
    if command not in ENDINGS:
        return ""
    with contextlib.suppress(Exception):  # an error of the search index has a class of its own
        return import_module("ddflow.api.refusal_ask").ask(root, agent)
    return ""


def reason_in(said: str) -> str:
    """What is said without the lines ddflow prints beside a reason, "" when that was all."""
    return " ".join(" ".join(x for x in said.splitlines() if not _ASIDE.match(x)).split())


def _answered(command: str, reason: str, outcome: str) -> bool:
    """Whether ``command`` did what was asked though its exit was not 0 (B50dcd4c8a4): a look that
    answers "no", or an approval request that was asked for and filed. What was refused (exit 3) of
    a look is a refusal, and so is a request that a gate files by itself."""
    try:
        first, *rest = shlex.split(command) or [""]
    except ValueError:  # over MCP the arguments are not quoted
        first, *rest = command.split() or [""]
    options = set(takewhile(lambda w: w != "--", rest))
    if outcome == RF.REFUSED:
        asked = ("--approval", "request") in pairwise(rest)
        asked = asked or bool(options & {"--approval=request", "approval=request"})
        return asked and _FILED.search(reason) is not None
    verb = first.split("_")[1:] or rest[:2]
    return bool(SHOWS.intersection(verb) or LOOKS & options)


def note(
    root: Path,
    agent: str | Callable[[], Any],
    command: str,
    reason: str,
    outcome: str = RF.REFUSED,
    *,
    ran: bool = True,
) -> None:
    """``agent`` was refused ``command``: its name, "" to resolve who this process is, or the call
    that resolves it. ``ran``: False for a line or a call that was not understood. Never raises."""
    try:
        if ran and _answered(command, reason, outcome):
            return
        if not (Path(root) / ".ddflow").is_dir():
            return
        cfg = Config.load(root)
        name = agent if isinstance(agent, str) else agent().id
        clean = redactor("log", cfg)
        said = clean.text(reason).text
        RF.store(root).add(
            RF.Refusal(
                now_iso(),
                name or ID.resolve(root, cfg, "").id,
                " ".join(clean.text(command).text.split())[:CHARS],
                (reason_in(said) or " ".join(said.split()))[:CHARS],
                outcome,
            )
        )
    except SOFT_ERRORS:  # best effort, as the kept final report
        return


def edit(repo: Path, who: Callable[[], Any], call: Any, result: Any, dry_run: bool) -> Any:
    """``result`` of an edit guard for the tool ``call``, noted when it refuses the edit."""
    if result is not None and result.deny and not dry_run:
        try:
            given = call.args or call.raw.get("tool_input") or {}
            where = next((str(v) for k, v in given.items() if "path" in k.lower() and v), "")
            shown = repo_rel(repo, where, strict=False) if where else ""
        except SOFT_ERRORS:  # a harness with another shape: the tool alone is noted
            shown = ""
        note(repo, who, f"{call.tool} {shown}".strip(), result.deny)
    return result
