"""What is said of a part that is sent again in pieces, and a note on a finding that calls something
missing when the reviewer did not see the whole change (Bf8933b8f09).

A reviewer is sent a large change in parts, and a part that it could not answer once more in pieces. It
then calls missing what stands in another one. ddflow looks for what the finding names in the whole
change and says where it is, so that the verdict is quick. It only adds the note: the finding keeps its
severity and its digest and still needs a verdict (coordinator, 2027-01-01; anything stronger is for the
operator). What is named is not proved to be right by standing there, and the note does not say so.

Ports and adapters: no IO here; the text of the change is handed in."""

from __future__ import annotations

import re
from collections.abc import Iterator, Mapping
from typing import Any

from ...core import unidiff
from .engine import _HUNK_HEAD, _line_deltas, chunk_files

#: Something is called absent. A list of words finds most ways to say it; one that it does not know
#: only leaves the note out.
_ABSENT = re.compile(
    r"\bmissing\b|\babsent\b|\bomit(?:s|ted)\b|\bnowhere\b|\bundefined\b|\bincomplete\b|\btruncated\b"
    r"|\bnever (?:\w+ )?(?:defined|imported|added|set|called|used|referenced|shown)\b"
    r"|(?:\bnot|n['\u2019]t) (?:\w+ )?(?:defined|imported|present|shown|visible|included|contain|appear|supplied)"
    r"|\bno (?:definition|import|such|test)\b",
    re.I,
)
_QUOTED = re.compile(r"``\s?(.+?)\s?``|`([^`\n]+)`")
_NAME = re.compile(r"[A-Za-z_]\w*")
#: A quote that is one name, `a.b()` or `[section].key`, and no longer piece of code.
_ONE = re.compile(r"[\w.\[\]]+(?:\(.*\))?")
#: The least a name must hold to be looked for, the most places a note names, the most of a line.
_ENOUGH, _PLACES, _LINE = 4, 3, 100


def piece_note(sent: str, piece: int, total: int) -> str:
    """What piece ``piece`` of ``total`` of a part says that was cut again after no answer came back."""
    if total == 1:
        return (
            "This part was cut again to fit: all its changes are here, lines around them that do not "
            "change were left out. It can begin or end inside a function."
        )
    return (
        f"This part was cut again to fit; this is piece {piece} of {total} of it, and the other "
        "pieces hold the rest of its changes. They can go on with the same files "
        f"({', '.join(chunk_files(sent))}). It can begin or end inside a function, and the manifest "
        "counts the lines of all pieces: no lines are missing because this piece does not show them. "
        "Judge only the lines shown here."
    )


def _named(detail: str) -> list[str]:
    """What ``detail`` quotes as code, whole; of a dotted name or a call, its last name too."""
    out: list[str] = []
    for groups in _QUOTED.findall(detail):
        quote = "".join(groups).strip()
        names = _NAME.findall(quote.split("(")[0]) if _ONE.fullmatch(quote) else []
        out += [t for t in (quote, *names[-1:]) if len(t) >= _ENOUGH]
    return list(dict.fromkeys(out))


def _after(diff: str) -> Iterator[tuple[str, int, str]]:
    """(file, line number, text) of every line ``diff`` shows of the files as they are after it."""
    for section in unidiff.sections(diff):
        path, number = unidiff.parse_section(section).path, 0
        for line in section.splitlines():
            if head := _HUNK_HEAD.match(line):
                number = int(head[3])
            elif number and _line_deltas(line)[1]:
                yield path, number, line[1:]
                number += 1


def _places(names: list[str], lines: list[tuple[str, int, str]], own: str) -> list[str]:
    """``file:line: text`` of the first lines that hold one of ``names``, the finding's own left out."""
    out: list[str] = []
    for name in names:
        word = re.compile(rf"(?<!\w){re.escape(name)}(?!\w)")
        for path, number, text in lines:
            at = f"{path}:{number}"
            if at != own and word.search(text):
                out.append(f"{at}: {text.strip()[:_LINE]}")
                break  # one place for a name says it
    return list(dict.fromkeys(out))[:_PLACES]


def note(res: Any, chunks: list[str], pieces: Mapping[int, int]) -> None:
    """Put the note on the findings of ``res`` that call something missing. ``chunks``: the parts of
    the change; ``pieces``: in how many a part was sent, for each that was cut again."""
    lines: list[tuple[str, int, str]] | None = None
    for f in res.findings:
        cut = pieces.get(f.chunk, 0)
        if (len(chunks) == 1 and not cut) or f.malformed or not _ABSENT.search(f.detail):
            continue
        lines = lines if lines is not None else [row for c in chunks for row in _after(c)]
        said = []
        if places := _places(_named(f.detail), lines, f.location.strip()):
            said.append("what it names is in this change at " + "; ".join(places))
        if cut > 1:
            said.append("the reviewer was sent this part in pieces, one at a time")
        if said:
            f.detail = f"(ddflow: {'. '.join(said)}.) {f.detail}"
