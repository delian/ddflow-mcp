"""Whether a re-record of pin files makes the same change as the one a person approved
(B-pin-approval-voided-by-each-sync).

An approval is bound to the change its request showed. When main moves, the pin files differ from
what they were, and the change may still be the very same: the approved change, applied to the files
as they are now, gives exactly what the re-record would write now, and the other way round. Anything
else is another change: another line, the same lines at another place,
another file, or a part of it that main has taken over.

Ports and adapters: no new port. Contents are kept as git blobs and merged by git through
`adapters.git`; the comparison is a function of those bytes."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from pathlib import Path

from ..adapters import git as G
from ..core.digest import content_digest
from . import pins_cover as PC
from . import pins_evidence as PE

#: path -> the content before and after (None: no such file).
Sides = Mapping[str, tuple[bytes | None, bytes | None]]
#: What a request showed: "new" is what the re-record writes, "owed" what the tree held already with
#: no approval on record; path -> the two blobs ("" for no file).
Change = dict[str, dict[str, list[str]]]

#: The most files a refusal names.
_NAMED = 3
_LINE = re.compile(r"^  change  : ([0-9a-f]{40})  ", re.MULTILINE)


class CannotCompare(Exception):
    """Nobody can say whether the change is the same."""


def _keep(repo: Path, content: bytes | None) -> str:
    """The blob of ``content``, written into the repository's objects."""
    if content is None:
        return ""
    r = G.run(repo, "hash-object", "-w", "--stdin", input=content)
    if not r.ok:
        raise CannotCompare(f"git could not keep a pin file's content: {r.err}")
    return r.out.strip()


def keep(repo: Path, new: Sides, owed: Sides) -> Change:
    """The change as it goes on record, its contents kept."""
    return {
        name: {path: [_keep(repo, side) for side in sides] for path, sides in sorted(group.items())}
        for name, group in (("new", new), ("owed", owed))
    }


def fingerprint(change: Change) -> str:
    text = json.dumps(change, sort_keys=True, separators=(",", ":"))
    return content_digest(text)[:40]


def line(change: Change) -> str:
    """The request's line that ties the person's answer to ``change``."""
    return f"  change  : {fingerprint(change)}  (what is approved; it holds when only main moves)"


def shown_in(text: str) -> str:
    """The fingerprint in a request's text, "" when it has none. Only ddflow starts a line of the
    text, so no word of an agent can be it."""
    found = _LINE.findall(text)
    return found[0] if len(found) == 1 else ""


def _content(repo: Path, blob: str) -> bytes | None:
    if not blob:
        return None
    r = G.run(repo, "cat-file", "blob", blob, binary=True)
    if not r.ok:
        raise CannotCompare("git no longer holds the contents that were shown")
    return r.out_bytes


def _same_file(repo: Path, then: list[str], now: list[str]) -> bool:
    """Each of the two changes, made on the other's file, gives exactly the other's result: neither
    does more, less or anything elsewhere. A file that comes, goes or is no text is only itself."""
    if then == now:
        return True
    (was, became), (is_now, becomes) = then, now
    return PC.merges_to(repo, is_now, was, became, becomes) and PC.merges_to(
        repo, was, is_now, becomes, became
    )


def _size(repo: Path, change: Change) -> str:
    """``N file(s), +a -r``, as the request counts."""
    pairs = [(path, b) for group in change.values() for path, b in group.items()]
    diffs = [PE.diff_text(p, _content(repo, b[0]), _content(repo, b[1])) for p, b in pairs]
    found = [d for d in diffs if d is not None]
    added, removed = sum(d.added for d in found), sum(d.removed for d in found)
    return f"{len(found)} file(s), +{added} -{removed}"


def difference(repo: Path, then: Change, now: Change) -> str:
    """What of ``now`` is not the approved change ``then``, or "" when it is the very same.
    Raises `CannotCompare`."""
    for group in ("new", "owed"):
        old, new = then.get(group, {}), now.get(group, {})
        odd = sorted(set(old) ^ set(new))
        odd += [p for p in old if p in new and not _same_file(repo, old[p], new[p])]
        if odd:
            left = len(odd) - _NAMED
            return (
                f"approved was {_size(repo, then)}, now it is {_size(repo, now)}; it differs in "
                f"{', '.join(odd[:_NAMED])}" + (f" and {left} more" if left > 0 else "")
            )
    return ""
