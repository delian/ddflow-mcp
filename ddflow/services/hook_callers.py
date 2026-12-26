"""Which lane a harness's subagent is, learnt from its own commands (B1704d29093).

Claude gives every tool call of a subagent the subagent's own id (`agent_id`), but no ddflow name:
that stands only in the commands it runs (`ddflow --agent lane-a claim L-1`). The name a subagent
claims or renews a lease with is kept beside its id, in this machine's `.ddflow/local/`, and names
its later file writes. Only those two verbs count: looking at another lane is not being it. The
last name wins, so a subagent that takes up another lane's work is that lane from then on.

It stops a mistake, not an adversary: the file is the subagent's to write like any other in
`.ddflow/local/`. Where it cannot be read or written, the caller stays unnamed.

Ports and adapters: a service; the file goes through `adapters.fsio`; no new port.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from ..adapters.fsio import LockTimeout, atomic_write, file_lock, read_text
from . import forbidden as FB

NAME = "hook-callers.json"
#: The verbs that say "I am this lane": they take or renew its lease.
_VERBS = frozenset({"claim", "heartbeat"})
#: The most subagents remembered; the oldest go first.
_KEPT = 500
#: How long a hook waits for another that is writing the file.
_LOCK_S = 2.0
_SOFT = (OSError, ValueError, TypeError, AttributeError, LockTimeout)


def sub_id(raw: Any) -> str:
    """The subagent's id in a hook's payload, "" for the session itself or another harness."""
    found = raw.get("agent_id") if isinstance(raw, dict) else ""
    return found if isinstance(found, str) else ""


def _path(repo: Path) -> Path:
    return Path(repo) / ".ddflow" / "local" / NAME


def _read(repo: Path) -> dict[str, str]:
    try:
        data = json.loads(read_text(_path(repo)))
    except _SOFT:
        return {}
    return {k: v for k, v in data.items() if isinstance(v, str)} if isinstance(data, dict) else {}


def name_in(command: str) -> str:
    """The lane name a command line claims or renews a lease with, the last one, or ""."""
    name = ""
    for words in FB.command_words(command):
        args = FB.ddflow_args(words)
        if args is None or FB.ddflow_verb(args) not in _VERBS:
            continue
        for i, word in enumerate(args):
            if word == "--agent" and i + 1 < len(args):
                name = args[i + 1]
            elif word.startswith("--agent="):
                name = word.partition("=")[2]
    return name


def learn(repo: Path, sub: str, command: str) -> None:
    """Remember the name ``sub`` uses in ``command``, if it uses one."""
    if not sub:
        return
    try:
        if not (name := name_in(command)):
            return
        with file_lock(_path(repo).with_suffix(".lock"), _LOCK_S):
            known = _read(repo)
            if list(known.items())[-1:] == [(sub, name)]:
                return
            known.pop(sub, None)  # the newest stands last, a renewed name too
            kept = dict(list(known.items())[-(_KEPT - 1) :]) | {sub: name}
            atomic_write(_path(repo), json.dumps(kept), fsync=False)
    except _SOFT:  # the caller stays unnamed
        return


def name_of(repo: Path, sub: str) -> str:
    """The lane name ``sub`` last claimed or renewed with, or ""."""
    return _read(repo).get(sub, "") if sub else ""
