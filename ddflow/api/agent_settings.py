"""`ddflow agent-settings FILE --from NEWFILE`: a change of agent settings, with consent.

The pre-tool hook refuses an agent's own edit (`services.forbidden_settings`); this is the way that
is open to it. A person's run writes at once. An agent files a request that shows the operator the
change; the approval is of this file going from its present content to exactly the new one, once.

Ports and adapters: composes the approval service, `services.agent_settings` and `adapters.fsio`,
`adapters.toml` and `adapters.platform`; no new port.
"""

from __future__ import annotations

import difflib
import json
import re
from pathlib import Path

from ..adapters import fsio
from ..adapters.platform import Posix
from ..adapters.toml import DEFAULT as TOML
from ..core import outcome as O
from ..core.digest import content_digest
from ..infra.fsio import file_lock
from ..services import agent_settings as AS
from ..services import identity as ID
from ..services.approvals import consume as CN
from ..services.approvals.canon import Canon
from ..services.redact_report import redactor
from ._base import _load

VERB = "agent-settings.write"
KIND = "agent-settings"
#: The most lines of the change a request shows, and the characters of each.
SHOWN_LINES = 40
LINE_CHARS = 200
#: A value whose name says it is a secret, in JSON or TOML: a server's key is not for the log.
_SECRET = re.compile(
    r"""((?:key|token|secret|password|passwd|authorization)\w*["']?\s*[:=]\s*)(["']).*?\2""", re.I
)


def write_agent_settings(
    repo: Path, file: str, source: str, *, reason: str = "", approval: str = "", agent: str = ""
) -> O.Outcome:
    """Put the text of ``source`` in the settings file ``file`` (from the project, or `~/...`)."""
    host, repo = Posix(), Path(repo)
    home = host.home_dir()
    target = home / file[2:] if file.startswith("~/") else repo / file
    if AS.which(target, AS.guarded(repo, home)) is None:
        why = f"{file} holds no agent settings ddflow guards: edit it as any other file"
        return O.failed(KIND, why, file=file)
    try:
        new = fsio.read_text(Path(source), encoding="utf-8")
    except (OSError, ValueError) as exc:
        return O.failed(KIND, f"cannot read the new content from {source}: {exc}", file=file)
    try:
        old = fsio.read_text(target, encoding="utf-8")
    except FileNotFoundError:
        old = ""
    except (OSError, ValueError) as exc:
        return O.failed(KIND, f"cannot read {file}: {exc}", file=file)
    if new == old:
        return O.nothing(KIND, f"{file} already holds exactly that", file=file)
    if (not old.strip() or _parses(target, old)) and not _parses(target, new):
        why = f"{source} is not valid {target.suffix[1:].upper()}: every agent would lose its settings"
        return O.refused(KIND, why, file=file)
    log, cfg, _st = _load(repo, agent)
    if ID.agent_marker(agent):
        canon = Canon(
            verb=VERB,
            agent=log.agent_id,
            item=file,
            target=content_digest(new)[:16],
            state=content_digest(f"{file}\0{old}\0{new}"),
        )
        hide = redactor("log", cfg)
        decided = CN.operator_gate(
            log,
            cfg,
            canon,
            approval_id=approval,
            reason=reason,
            auto=False,
            extra=lambda: [hide.text(line).text for line in shown(old, new)],
        )
        if not decided.ok:
            return O.refused(KIND, decided.message, file=file)
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        with file_lock(target):  # the lock ddflow's own hook writers take
            now = fsio.read_text(target, encoding="utf-8") if target.exists() else ""
            if now != old:
                return O.refused(KIND, f"{file} changed just now: nothing was written", file=file)
            fsio.replace_text(target, new)
    except (OSError, ValueError) as exc:
        return O.failed(KIND, f"cannot write {file}: {exc}", file=file)
    return O.ok(KIND, file=file, path=str(target))


def shown(old: str, new: str) -> list[str]:
    """The change as the operator reads it: bounded, and without a secret's value."""
    lines = list(difflib.unified_diff(old.splitlines(), new.splitlines(), lineterm="", n=1))[2:]
    out = [_SECRET.sub(r"\1\2***\2", line)[:LINE_CHARS] for line in lines[:SHOWN_LINES]]
    if len(lines) > SHOWN_LINES:
        out.append(f"({len(lines) - SHOWN_LINES} more changed lines: compare the files)")
    return ["the change:", *(f"  {line}" for line in out)]


def _parses(path: Path, text: str) -> bool:
    """Whether ``text`` is what the file's name says. A file with comments in it (JSONC) does not
    parse as JSON before the change either, and is then not judged."""
    try:
        if path.suffix == ".json":
            json.loads(text)
        elif path.suffix == ".toml":
            TOML.loads(text)
    except ValueError:
        return False
    return True
