"""Which contents of the agent settings are settled: ddflow wrote them, a person kept them, or the
operator approved them (Q4287e32211, after D76f85e03b4).

The pre-tool hook sees a tool call; it does not see an interpreter's own write, a `git checkout` or
a lane's branch. So the digest of every settled content is kept, per file, in
`.ddflow/local/agent-settings-record.json`: a lane's merge that brings another content needs the
operator, and doctor names a file in force that holds one.

What it can and cannot show: it shows THAT a file holds something nobody settled, never who put it
there. A file is taken as it is the first time it is looked at. What ddflow writes over an unsettled
change stays unsettled, so running `ddflow adopt` afterwards settles nothing. An agent's edit of the
record is refused by the hook (`agent_settings.guarded`), but it proves nothing against a process
that writes it past the hook (same user, same rights).

Ports and adapters: a service; files go through `adapters.fsio`, and no new port is introduced.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from functools import partial
from pathlib import Path
from typing import Any

from ..adapters.fsio import LockTimeout, atomic_write, file_lock, read_text
from ..adapters.platform import Posix
from ..core.digest import content_digest
from . import agent_settings as AS
from .settings_recording import heard_by

LOCK_WAIT_S = 2.0
#: The most settled contents kept of one file (the newest), and the files one note names.
KEPT = 100
NAMED = 6
SOFT = (OSError, ValueError, TypeError, LookupError, AttributeError, LockTimeout)

#: ``{file: digest of its content}`` ("": deleted); a file of the project by its path in it, else
#: by its own.
Seen = dict[str, str]


_EMPTY = content_digest(b"")


def path_of(repo: Path) -> Path:
    return AS.record_of(Path(repo))


def _digest(path: Path) -> str | None:
    try:
        return content_digest(path.read_bytes())
    except OSError:  # not there, or not to be read: nothing to compare
        return None


def seen(tree: Path) -> Seen:
    """The settings as they are now, of the checkout ``tree`` and of the home folder."""
    tree, home = AS.absolute(tree), Posix().home_dir()
    known = AS.guarded(tree, home)
    files = [at for at in known.files if at != AS.record_of(tree)]
    files += [f for at in known.dirs if at.is_dir() for f in sorted(at.rglob("*")) if f.is_file()]
    found = {key(f, tree): _digest(f) for f in files}
    return {k: v for k, v in found.items() if v is not None}


def key(path: Path, tree: Path) -> str:
    return str(path.relative_to(tree)) if path.is_relative_to(tree) else str(path)


def _read(repo: Path) -> dict[str, Any] | None:
    """The record, or None when there is none. Raises when it cannot be read."""
    if not path_of(repo).exists():
        return None
    record = json.loads(read_text(path_of(repo), encoding="utf-8"))
    if not isinstance(record["settled"], dict) or not isinstance(record["homes"], list):
        raise ValueError("not a record")
    return record


def _load(repo: Path) -> dict[str, Any]:
    """The record, with what is in force taken as it is where nothing looked before: the project,
    and each home folder (a lane has its own). Called under the lock."""
    record = _read(repo)
    fresh = record is None
    record = record or {"homes": [], "settled": {}}
    home = str(Posix().home_dir())
    if fresh or home not in record["homes"]:
        for file, digest in seen(repo).items():
            if fresh or file.startswith("/"):
                _add(record, file, digest)
        record["homes"].append(home)
        atomic_write(path_of(repo), json.dumps(record, indent=1) + "\n")
    return record


def _add(record: dict[str, Any], file: str, digest: str) -> None:
    if not digest:  # deleted, with consent: what it held is not settled any more
        record["settled"][file] = []
        return
    kept = [d for d in record["settled"].get(file, []) if d != digest]
    record["settled"][file] = [*kept, digest][-KEPT:]


@contextmanager
def _held(repo: Path) -> Iterator[dict[str, Any]]:
    path_of(repo).parent.mkdir(parents=True, exist_ok=True)
    with file_lock(path_of(repo).with_suffix(".lock"), LOCK_WAIT_S):
        yield _load(repo)


def settle(repo: Path, now: Seen) -> None:
    """Put these contents on record. Raises when it cannot: the caller promised to."""
    with _held(repo) as record:
        for file, digest in now.items():
            _add(record, file, digest)
        atomic_write(path_of(repo), json.dumps(record, indent=1) + "\n")


def unsettled(repo: Path, now: Seen) -> list[str]:
    """The files of ``now`` that hold what is not on record. Raises when the record cannot be read."""
    with _held(repo) as record:
        return sorted(f for f, d in now.items() if d not in record["settled"].get(f, []))


@contextmanager
def ddflow_writes(repo: Path, tree: Path) -> Iterator[None]:
    """Inside, what ddflow's own writers put in the settings of ``tree`` is settled."""
    with suppress(*SOFT):
        unsettled(repo, {})  # what is in force is taken as it is before the first write, not after
    with heard_by(partial(_recording, Path(repo), AS.absolute(tree))):
        yield


@contextmanager
def _recording(repo: Path, tree: Path, path: Path, text: str) -> Iterator[None]:
    """Around one write of ``text``: exactly that is settled, whatever else is written meanwhile.
    Not when the file held something unsettled just before: ddflow merges into what it finds, and
    would settle it along. The record stands beside the write and never fails it: what is not on
    record is named by doctor, never taken for settled."""
    file, before, clean = key(AS.absolute(path), tree), _digest(path), False
    with suppress(*SOFT):
        # empty is as good as not there (a writer's lock makes the file): nothing to merge into
        clean = before in (None, _EMPTY) or not unsettled(repo, {file: before})
    yield
    if clean:
        with suppress(*SOFT):
            settle(repo, {file: content_digest(text.encode())})


def note(repo: Path) -> str:
    """What doctor says about settings in force that nobody settled, or ""."""
    try:
        found = unsettled(repo, seen(repo))
    except SOFT as exc:
        return (
            f"the record of agent settings {path_of(repo)} cannot be read ({exc}), so a change past "
            "the hook cannot be told; a person may delete it to take the files as they are"
        )
    if not found:
        return ""
    more = f" and {len(found) - NAMED} more" if len(found) > NAMED else ""
    return (
        f"agent settings changed outside ddflow, not saying by whom: {', '.join(found[:NAMED])}{more}. "
        "Look at them; a person keeps one with `ddflow agent-settings FILE --from FILE`"
    )
