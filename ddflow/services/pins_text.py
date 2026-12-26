"""Three-way merge of a pin file that mixes generated regions with hand-written prose (B86a970f727).

A generated region is a stamped block, `<!-- ddflow:begin NAME ... -->` to `<!-- ddflow:end NAME -->`.
The driver of the git merge and the merge queue's integrator share this one implementation: the
prose around the blocks is merged normally and a real prose conflict stays a conflict; a block
both sides changed is merged row by row, so neither side's rows are lost where no recipe runs
afterwards (a linked worktree; the post-merge hook and `queue run`'s pin step re-record it). A file with no block at all is generated whole:
the hunks that conflict take our side, the rest of both sides is kept, and the recipe decides.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from pathlib import Path

from ..core.digest import content_digest
from ..infra import fsio
from ..infra import git as G

# One conflict hunk of `git merge-file -L ours -L base -L theirs` (no diff3 base section).
_HUNK = re.compile(r"<<<<<<< ours\n(.*?)=======\n(.*?)>>>>>>> theirs\n", re.S)
# A number the README states as a count of generated things ("320 knobs", "5 of the 320").
_DIGITS = re.compile(
    r"\d+(?= (?:knobs|tools|commands|sections|flags)\b)|(?<=of the )\d+(?=\)| knobs\b)"
)


def _counts_only(m: re.Match[str]) -> str:
    """A hunk whose two sides differ only in a stated count of generated things ("320 knobs" against
    "323 knobs"): our side, which the recipe re-records after the merge (Be71986b1d3)."""
    ours, theirs = m.group(1), m.group(2)
    same = _DIGITS.sub("#", ours) == _DIGITS.sub("#", theirs)
    return ours if same else m.group(0)


_BLOCK = re.compile(r"<!-- ddflow:begin (\S+)[^\n]*?-->.*?<!-- ddflow:end \1 -->", re.S)


# One hunk of `git merge-file --diff3`: ours, the base, theirs.
_HUNK3 = re.compile(r"<{7} ours\n(.*?)\|{7} base\n(.*?)={7}\n(.*?)>{7} theirs\n", re.S)
#: A block as a recipe writes it: each marker on a line of its own.
_OWN_LINES = re.compile(r"<!-- [^\n>]*-->\n(?:.*\n)?<!-- [^\n>]*-->", re.S)
_SHA = re.compile(r"(?<= sha=)[0-9a-f]+")


def _row(line: str) -> str:
    """What a generated line is about: a table row's first cell, else the line less its counts."""
    return line[1:].partition("|")[0].strip() if line.startswith("|") else _DIGITS.sub("#", line)


def _count(block: str) -> int:
    """The rows of a block's tables: not a table's header, nor the line under it."""
    heads = len(re.findall(r"^\|[-:| ]+$", block, re.M))
    return len(re.findall(r"^\|", block, re.M)) - 2 * heads


def _recounted(text: str, sides: Iterable[tuple[str, int]], rows: int) -> str:
    """``text`` with the stated row count corrected to ``rows``, on the lines that give it: in each
    of ``sides`` (its text, its rows) the line states that side's own count, so a number that only
    happens to be the same stays."""
    said = [
        ({_DIGITS.sub("#", x) for x in side.split("\n") if str(n) in _DIGITS.findall(x)}, str(n))
        for side, n in sides
    ]
    about, old = set.intersection(*(lines for lines, _ in said)), {n for _, n in said}
    return "\n".join(
        _DIGITS.sub(lambda m: str(rows) if m[0] in old else m[0], x)
        if _DIGITS.sub("#", x) in about
        else x
        for x in text.split("\n")
    )


def _rows_of_both(m: re.Match[str]) -> str:
    """A hunk both sides wrote in a generated block: our lines, less what they alone dropped,
    with the lines they alone added or changed. A row both changed stays ours: the recipe says."""
    ours, base, theirs = (x.splitlines(keepends=True) for x in m.groups())
    was, now = {_row(x): x for x in base}, {_row(x): x for x in theirs}
    out = []
    for line in ours:
        key = _row(line)
        if was.get(key) != line:
            out.append(line)  # ours: added or changed here
        elif key in now:
            out.append(now[key])
    out += [x for x in theirs if _row(x) not in {_row(x) for x in ours} | set(was)]
    in_order = [_row(x) for x in ours] == sorted(_row(x) for x in ours)
    return "".join(sorted(out, key=_row) if in_order else out)


def _merge_block(ours: str, base: str, theirs: str) -> str:
    """A generated block both sides changed, merged row by row under a stamp of what it now says."""
    if not all(_OWN_LINES.fullmatch(x) for x in (ours, base, theirs)):
        return ours  # content beside a marker: which part is a row cannot be told
    (head, o), (_, b), (_, t) = (x.split("\n", 1) for x in (ours, base, theirs))
    flags = ("--diff3", "-L", "ours", "-L", "base", "-L", "theirs")
    code, out = _merge_file((o.encode(), b.encode(), t.encode()), *flags)
    if code < 0:
        return ours
    rest = _HUNK3.sub(_rows_of_both, out.decode("utf-8", errors="replace") + "\n")[:-1]
    rest = _recounted(rest, [(x, _count(x)) for x in (o, b, t)], _count(rest))
    body = rest.rsplit("\n", 1)[0]
    return _SHA.sub(lambda m: content_digest(body, length=len(m[0])), head) + "\n" + rest


def _block_of(ours: str, base: str, theirs: str) -> str:
    """The generated block to keep, "" standing for a side that has none. One only the incoming
    side changed is taken from it: `git merge main` in a linked worktree must not drop main's
    regenerated region (B8bb24fad16). One both sides changed is merged (B-pinsregen-premerge-code);
    one with no common base keeps our side."""
    if theirs and ours == base:
        return theirs
    if ours and base and theirs and base != theirs != ours:
        return _merge_block(ours, base, theirs)
    return ours or theirs or base


def _hole(name: str) -> str:
    return f"<<<ddflow-generated {name}>>>"


def _blocks(text: str) -> dict[str, str]:
    return {m.group(1): m.group(0) for m in _BLOCK.finditer(text)}


def _holed(text: str) -> str:
    return _BLOCK.sub(lambda m: _hole(m.group(1)), text)


def _merge_file(files: tuple[bytes, bytes, bytes], *flags: str) -> tuple[int, bytes]:
    """`git merge-file` over (ours, base, theirs): (conflicts, merged); conflicts < 0 when git
    cannot merge them (binary content)."""
    with fsio.scratch_dir("ddflow-pt.") as d:
        for name, data in zip(("ours", "base", "theirs"), files, strict=True):
            (d / name).write_bytes(data)
        r = G.run(d, "merge-file", "-q", *flags, "ours", "base", "theirs")
        merged = (d / "ours").read_bytes()
        # A failure to merge (binary) exits 255, which no count of conflicts is: the count is
        # believed only when the conflict markers are there.
        code = r.code if r.code == 0 or (r.code > 0 and b"\n=======\n" in merged) else -1
        return (-1 if r.err else code), merged


def merge_pin_text(ours: bytes, base: bytes, theirs: bytes) -> tuple[bytes, bool]:
    """(result, conflicted): the pin file's three versions merged. ``conflicted`` is true when
    the result holds conflict markers because of prose both sides edited; content git cannot
    merge at all (binary) keeps our side."""
    try:
        o, b, t = (x.decode("utf-8") for x in (ours, base, theirs))
    except UnicodeDecodeError:  # no blocks can be told apart: merge the bytes, conflicts stay
        code, out = _merge_file((ours, base, theirs))
        return (ours, False) if code < 0 else (out, code > 0)
    if not (_blocks(o) or _blocks(b) or _blocks(t)):
        code, out = _merge_file((ours, base, theirs), "--ours")
        return (ours, False) if code < 0 else (out, False)
    code, out = _merge_file(
        tuple(_holed(x).encode() for x in (o, b, t)), "-L", "ours", "-L", "base", "-L", "theirs"
    )  # type: ignore[arg-type]
    if code < 0:
        return ours, False
    text = out.decode("utf-8", errors="replace")
    if code > 0:
        text = _HUNK.sub(_counts_only, text)
        code = text.count("<<<<<<< ours\n")
    b_blocks, t_blocks, o_blocks = _blocks(b), _blocks(t), _blocks(o)
    for name in {**b_blocks, **t_blocks, **o_blocks}:
        if _hole(name) not in text:
            continue  # dropped by a side, or by both
        kept = _block_of(o_blocks.get(name, ""), b_blocks.get(name, ""), t_blocks.get(name, ""))
        if name in o_blocks and name in b_blocks and name in t_blocks:
            sides = [(_holed(x), _count(_blocks(x)[name])) for x in (o, b, t)]
            text = _recounted(text, sides, _count(kept))
        text = text.replace(_hole(name), kept)
    return text.encode(), code > 0


def merge_into(ours: Path, base: Path, theirs: Path) -> bool:
    """The git merge driver's job on the three files it is given: the result replaces ``ours``.
    True when a prose conflict remains in it."""
    result, conflicted = merge_pin_text(ours.read_bytes(), base.read_bytes(), theirs.read_bytes())
    ours.write_bytes(result)
    return conflicted
