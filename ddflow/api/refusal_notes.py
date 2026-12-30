"""Note a refusal where it is answered, for the closing report (`services.refusals`).

The command line (`surfaces.cli_parser`), the MCP server (`surfaces.mcp._refusals`) and the edit
guard (`api.setup.hooks`) call this after the answer is settled. It is best effort: it changes no
answer and no exit code, and it writes only for an agent of an adopted project. A command that the
forbidden-commands hook refused is not noted again: that hook records it itself."""

from __future__ import annotations

import contextlib
from collections.abc import Callable
from importlib import import_module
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

__all__ = ["CHARS", "ENDINGS", "FAILED", "REFUSED", "at_the_end", "edit", "keep", "note"]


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


def _why(said: str) -> str:
    """The reason without the notes that some commands print before it."""
    lines = [x for x in said.splitlines() if not x.lstrip().startswith(("NOTE:", "RECALL:"))]
    return " ".join(" ".join(lines).split()) or " ".join(said.split())


def note(
    root: Path, agent: str | Callable[[], Any], command: str, reason: str, outcome: str = RF.REFUSED
) -> None:
    """``agent`` was refused ``command``: its name, "" to resolve who this process is, or the call
    that resolves it. Never raises."""
    try:
        if not (Path(root) / ".ddflow").is_dir():
            return
        cfg = Config.load(root)
        name = agent if isinstance(agent, str) else agent().id
        clean = redactor("log", cfg)
        RF.store(root).add(
            RF.Refusal(
                now_iso(),
                name or ID.resolve(root, cfg, "").id,
                " ".join(clean.text(command).text.split())[:CHARS],
                _why(clean.text(reason).text)[:CHARS],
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
