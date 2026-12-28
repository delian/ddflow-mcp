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
#: sub id -> its name and the items it named with it, in one line. A file of its own: a ddflow that
#: does not know it still reads the names.
ITEMS = "hook-caller-items.json"
#: The verbs that say "I am this lane": they take or renew its lease.
_VERBS = frozenset({"claim", "heartbeat"})
#: The most subagents remembered; the oldest go first.
_KEPT = 500
#: The most items remembered per subagent, the newest.
_ITEMS_KEPT = 20
#: How long a hook waits for another that is writing the file.
_LOCK_S = 2.0
_SOFT = (OSError, ValueError, TypeError, AttributeError, LockTimeout)


def sub_id(raw: Any) -> str:
    """The subagent's id in a hook's payload, "" for the session itself or another harness."""
    found = raw.get("agent_id") if isinstance(raw, dict) else ""
    return found if isinstance(found, str) else ""


def _path(repo: Path) -> Path:
    return Path(repo) / ".ddflow" / "local" / NAME


def _read(repo: Path, name: str = NAME) -> dict[str, str]:
    try:
        data = json.loads(read_text(_path(repo).with_name(name)))
    except _SOFT:
        return {}
    return {k: v for k, v in data.items() if isinstance(v, str)} if isinstance(data, dict) else {}


def _words_in(command: str) -> tuple[str, list[str]]:
    """The lane name a command line claims or renews a lease with, the last one ("" for none), and
    the words of those commands that may be its items."""
    name, words = "", []
    for line in FB.command_words(command):
        args = FB.ddflow_args(line)
        if args is None or FB.ddflow_verb(args) not in _VERBS:
            continue
        said = ""
        for i, word in enumerate(args):
            if word == "--agent" and i + 1 < len(args):
                said = args[i + 1]
            elif word.startswith("--agent="):
                said = word.partition("=")[2]
        if said and said != name:
            name, words = said, []
        if said:
            words += [w for w in args if w not in _VERBS and not w.startswith("-") and w != said]
    return name, words


def learn(repo: Path, sub: str, command: str) -> None:
    """Remember the name ``sub`` uses in ``command``, if it uses one, and the items it names."""
    if not sub:
        return
    try:
        name, words = _words_in(command)
        if not name:
            return
        with file_lock(_path(repo).with_suffix(".lock"), _LOCK_S):
            _keep(repo, NAME, sub, name)
            was = _read(repo, ITEMS).get(sub, "").split()
            old = was[1:] if was[:1] == [name] else []
            new = [w for w in dict.fromkeys(words) if w and not w.split()[1:]]  # one word each
            items = [*(w for w in old if w not in new), *new][-_ITEMS_KEPT:]
            _keep(repo, ITEMS, sub, " ".join([name, *items]))
    except _SOFT:  # the caller stays unnamed
        return


def _keep(repo: Path, file: str, sub: str, value: str) -> None:
    """Put ``sub: value`` last in ``file``; under the lock."""
    known = _read(repo, file)
    if list(known.items())[-1:] == [(sub, value)]:
        return
    known.pop(sub, None)  # the newest stands last, a renewed name too
    kept = dict(list(known.items())[-(_KEPT - 1) :]) | {sub: value}
    atomic_write(_path(repo).with_name(file), json.dumps(kept), fsync=False)


def name_of(repo: Path, sub: str) -> str:
    """The lane name ``sub`` last claimed or renewed with, or ""."""
    return _read(repo).get(sub, "") if sub else ""


def named_items(repo: Path, sub: str) -> tuple[str, frozenset[str]]:
    """The lane name ``sub`` last used, and the words that may be items in the claims and renewals it
    made under it, without those that another subagent named under the same name. A command is learnt
    before it runs, so one that failed is among them: an item is the subagent's own only when it is
    held under this name and nobody else claimed it so. A lane that goes on as a new subagent shares
    its item with the old one, and is not known for certain either."""
    known = {k: v.split() for k, v in _read(repo, ITEMS).items()}
    name, *words = (known.pop(sub, []) if sub else []) or [""]
    others = {w for n, *rest in filter(None, known.values()) if n == name for w in rest}
    return name, frozenset(words) - others
