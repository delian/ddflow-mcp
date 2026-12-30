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
from collections import Counter
from collections.abc import Callable, Iterable
from functools import partial
from itertools import pairwise
from pathlib import Path

from ..core.digest import content_digest
from ..infra import fsio
from ..infra import git as G
from .pins_conflict import take_side

# One conflict hunk of `git merge-file -L ours -L base -L theirs` (no diff3 base section).
_HUNK = re.compile(r"<<<<<<< ours\n(.*?)=======\n(.*?)>>>>>>> theirs\n", re.S)
# A number the README states as a count of generated things ("320 knobs", "5 of the 320").
_THINGS = r"(?:knobs|tools|commands|sections|flags)\b"
_DIGITS = re.compile(rf"\d+(?= {_THINGS})|(?<=of the )\d+(?=\)| knobs\b)")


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
#: What a conflict in generated text says on its last line: the recipe settles it, not a person.
SETTLE = "text ddflow generates; settle any other conflict, then `ddflow pins regenerate` writes it"
_LAST = f">>>>>>> theirs: {SETTLE}\n"
Name = Callable[[str], str]
_NUMBER = re.compile(r"(?<![\w.])\d+(?![\w.])")
_SHA = re.compile(r"(?<= sha=)[0-9a-f]+")


def _cells(line: str) -> list[str]:
    """The cells of a table line, whose closing pipe may be left out."""
    cells = [c.strip() for c in re.split(r"(?<!\\)\|", line)[1:]]
    return cells if cells and cells[-1] else cells[:-1]


def _identity(blocks: Iterable[str]) -> Name:
    """What names a line of these blocks. Of a table row, the first column whose cells tell the
    rows of each block apart, one of `marked` names before any other: the tool in README/tools,
    where the group is first and can change. With no such column, the whole row; of any other
    line, the line less its numbers."""
    tables = [_rows(b) for b in blocks]
    least = min((len(r) for t in tables for r in t), default=0)
    apart = [n for n in range(least) if all(len({r[n] for r in t}) == len(t) for t in tables)]
    marked = [n for n in apart if all(r[n].startswith("`") for t in tables for r in t)]
    key = next(iter(marked + apart), None)

    def name(line: str) -> str:
        if not line.startswith("|"):
            return _NUMBER.sub("#", line)
        cells = _cells(line)
        return line if key is None or key >= len(cells) else f"| {cells[key]}"

    return name


def _heads(lines: list[str]) -> set[int]:
    """Where the heads of the tables in ``lines`` are: the header and the line under it."""
    rule = {n for n, x in enumerate(lines) if re.fullmatch(r"\|[-:| ]+", x)}
    return rule | {n - 1 for n in rule}


def _rows(block: str) -> list[list[str]]:
    """The cells of each row of a block's tables, less their heads."""
    lines = block.split("\n")
    heads = _heads(lines)
    return [_cells(x) for n, x in enumerate(lines) if x.startswith("|") and n not in heads]


def _tallies(before: str, about: str, tables: list[list[list[str]]]) -> list[tuple[int, ...]]:
    """What a number between the words ``before`` and ``about`` counts, by each of ``tables``:
    the sections (`a` of `a.one`) or the rows with a value the words name ("2 in the `core` tier"),
    or, when they name what ddflow counts, the rows: "Mode 2" beside two rows is no total."""
    if re.match(r"\W*sections?\b", about):
        return [tuple(len({r[0].partition(".")[0] for r in rows}) for rows in tables)]
    named = {(n, c) for t in tables for r in t for n, c in enumerate(r) if c and f"`{c}`" in about}
    total = re.match(rf"\W*(?:\w+ )?{_THINGS}", about) or (
        before.endswith("of the ") and about.startswith(")")
    )
    return [
        *(
            tuple(sum(r[n : n + 1] == [c] for r in rows) for rows in tables)
            for n, c in sorted(named)
        ),
        *([tuple(map(len, tables))] if total else []),
    ]


def _plain(written: str, before: str, after: str) -> bool:
    """Whether a number, as ``written`` between two pieces of its line, can be a count. A part of
    40,000 or of 00:05 or of a date is none (a lone sign stands between it and the next number), and
    neither is 007."""
    alone = not {before, after} & set(",:-/")
    return alone and (written == "0" or not written.startswith("0"))


def _recounted(text: str, sides: list[tuple[str, str]], merged: str) -> str:
    """``text`` with the lines that state a table's row count corrected to the ``merged`` block,
    ``sides`` being (its text, its block) for ours, the base and theirs. A line is one of those
    when each side has it with its own count, so a number that only happens to be the same stays.
    Each of its numbers is made the tally that it was on all three sides. Any other keeps the text
    the merge gave it: one that no tally of the table explains, a part of a longer number (`_plain`),
    and those of two lines that differ only in their numbers."""
    tables = [_rows(b) for b in (*(b for _, b in sides), merged)]
    stated: list[dict[str, set[tuple[int, ...]]]] = [{} for _ in sides]
    for (side, _), rows, here in zip(sides, tables, stated, strict=False):
        for line in side.split("\n"):
            numbers = tuple(int(x) for x in _NUMBER.findall(line))
            if len(rows) in numbers and not line.startswith("|"):
                here.setdefault(_NUMBER.sub("#", line), set()).add(numbers)

    def corrected(line: str) -> str:
        plain = _NUMBER.sub("#", line)
        said = [one for here in stated if len(nums := here.get(plain, ())) == 1 for one in nums]
        if line.startswith("|") or len(said) != len(sides):
            return line
        words = pairwise(_NUMBER.split(line))
        new = iter(
            next((str(t[-1]) for t in _tallies(*around, tables) if t[:-1] == at), written)
            if _plain(written, *around)
            else written
            for written, around, at in zip(
                _NUMBER.findall(line), words, zip(*said, strict=True), strict=True
            )
        )
        return _NUMBER.sub(lambda _: next(new), line)

    return "\n".join(map(corrected, text.split("\n")))


def _outdated(merged: str, sides: tuple[str, str]) -> bool:
    """Whether a line taken from one of the ``sides`` into the ``merged`` block still states the
    tally of that side's table, which is no longer the tally: `_recounted` found no proof of it."""
    rows, lines = _rows(merged), set(merged.split("\n"))
    for side in sides:
        tables = [_rows(side), rows]
        for line in lines.intersection(side.split("\n")):
            if line.startswith("|"):
                continue
            stated = zip(pairwise(_NUMBER.split(line)), _NUMBER.findall(line), strict=True)
            if any(
                was == int(n) != now
                for a, n in stated
                if _plain(n, *a)
                for was, now in _tallies(*a, tables)
            ):
                return True
    return False


def _keyed(lines: list[str], name: Name) -> dict[tuple[str, int], str]:
    """The lines by name; of lines with one name, each by its place among them."""
    seen: Counter[str] = Counter()
    out = {}
    for line in lines:
        key = name(line)
        out[key, seen[key]] = line
        seen[key] += 1
    return out


def _merged_rows(ours: list[str], base: list[str], theirs: list[str], name: Name) -> list[str]:
    """Our lines, less what they alone dropped, with the lines they alone added or changed. A line
    both changed stays ours: the recipe says."""
    mine, was, now = (_keyed(x, name) for x in (ours, base, theirs))
    out = []
    for key, line in mine.items():
        if was.get(key) != line:
            out.append(line)  # ours: added or changed here
        elif key in now:
            out.append(now[key])
    return out + [x for key, x in now.items() if key not in mine and key not in was]


def _untold(ours: list[str], base: list[str], theirs: list[str], name: Name) -> bool:
    """Whether what became of the ``base`` text cannot be told from two sides that both changed it:
    a line both reworded; one that a side reworded and the other gave a new count (the new words
    were written of the old one); several that differ only in a number."""
    if ours == theirs or base in (ours, theirs):
        return False
    both = {name(x) for x in ours} & {name(x) for x in theirs}

    def repeated(side: list[str]) -> bool:
        numbered = [y for x in side if (y := _NUMBER.sub("#", x)) != x]
        return len(set(numbered)) < len(numbered)

    lost = any(x not in ours and x not in theirs and name(x) not in both for x in base)
    return lost or any(map(repeated, (ours, base, theirs)))


def _clash(ours: list[str], base: list[str], theirs: list[str], name: Name) -> bool:
    """Whether each side added its own row and only a value makes them one. Two rows of one `marked`
    name are one row, which stays ours."""
    mine, was, now = (_keyed(x, name) for x in (ours, base, theirs))
    both = [k for k in mine if k in now and k not in was and not k[0].startswith("| `")]
    return any(mine[k] != now[k] for k in both)


def _rows_of_both(m: re.Match[str], name: Name, in_order: bool, heads: set[str]) -> str:
    """A hunk both sides wrote in a generated block, merged by `_merged_rows`. A conflict is left of
    text that cannot be (`_untold`), and of rows and text at one place, whose order cannot be told
    unless the text below the rows is the same, and of two new rows that `_clash`. ``heads`` are the lines at the top of a table."""
    sides = [x.splitlines(keepends=True) for x in m.groups()]
    rows = [[x for x in side if x.startswith("|")] for side in sides]
    text = [[x for x in side if not x.startswith("|")] for side in sides]
    if not any(rows):
        if not _untold(*text, name):
            return "".join(_merged_rows(*text, name))
    elif all(sides[n] == rows[n] + text[0] for n in (0, 2)) and not _clash(*rows, name):
        out = _merged_rows(*rows, name)
        if in_order:
            top = [x for x in out if x.rstrip("\n") in heads]
            out = top + sorted((x for x in out if x not in top), key=name)
        return "".join(out + text[0])
    return f"<<<<<<< ours\n{m[1]}=======\n{m[3]}{_LAST}"


def _stamped(head: str, rest: str, sides: list[str]) -> str:
    """Our begin marker ``head`` with the stamp of the merged ``rest``, in the way both sides are
    stamped: over the body with its last newline (`fsio.Managed`) or without (README's regions).
    A side that does not match its stamp was edited by hand; the old stamp stays, and says so."""

    def digest(block: str, end: int) -> str:
        body = block.rsplit("\n", 1)[0] + "\n"
        return content_digest(body[: len(body) - end])

    for end in (0, 1):
        if all(
            (sha := _SHA.search(x)) and digest(x.partition("\n")[2], end).startswith(sha[0])
            for x in sides
        ):
            return _SHA.sub(lambda m: digest(rest, end)[: len(m[0])], head)  # noqa: B023
    return head


class _Unmergeable(Exception):
    """A generated block with no place for the marks of a conflict."""


def _merged_body(o: str, b: str, t: str, heads: set[str]) -> str:
    """The bodies of a block merged row by row, "" when that cannot be done."""
    flags = ("--diff3", "-L", "ours", "-L", "base", "-L", "theirs")
    code, out = _merge_file((o.encode(), b.encode(), t.encode()), *flags)
    if code < 0:
        return ""
    name = _identity((o, b, t))
    rows = [name(x) for x in o.split("\n") if x.startswith("|")][2:]  # less the head
    hunk = partial(_rows_of_both, name=name, in_order=rows == sorted(rows), heads=heads)
    rest = _HUNK3.sub(hunk, out.decode("utf-8", errors="replace") + "\n")[:-1]
    rest = _recounted(rest, [(x, x) for x in (o, b, t)], take_side(rest, "ours"))
    return "" if _outdated(take_side(rest, "ours"), (o, t)) else rest


def _merge_block(ours: str, base: str, theirs: str) -> str:
    """A generated block both sides changed, merged row by row under a stamp of what it now says.
    A conflict as a whole: one both sides added, each its own (no base tells what a total was), one
    whose table has another head on each side (the rows of one do not fit the other), one with a
    total that may be out of date, and one that git could not merge."""
    if not (_OWN_LINES.fullmatch(ours) and _OWN_LINES.fullmatch(theirs)):
        raise _Unmergeable  # content beside a marker, as no recipe writes it
    (head, o), (_, t) = (x.split("\n", 1) for x in (ours, theirs))
    if o == t:
        return ours
    tops = [[x[n] for n in sorted(_heads(x))] for x in (o.split("\n"), t.split("\n"))]
    rest = ""
    if _OWN_LINES.fullmatch(base) and tops[0] == tops[1]:
        rest = _merged_body(o, base.split("\n", 1)[1], t, set(tops[0]))
    if not rest:
        end = o.rsplit("\n", 1)[-1]
        mine, their = (x[: x.rfind("\n") + 1] for x in (o, t))  # "" of an empty block
        return f"{head}\n<<<<<<< ours\n{mine}=======\n{their}{_LAST}{end}"
    # stamped as what `pins regenerate` starts from: our side of a conflict left in it
    return _stamped(head, take_side(rest, "ours"), [ours, theirs]) + "\n" + rest


def _block_of(ours: str, base: str, theirs: str) -> str:
    """The generated block to keep, "" standing for a side that has none; asked only for a block
    that is still in the merged text, so for none that a side removed. One only the incoming side
    changed is taken from it: `git merge main` in a linked worktree must not drop main's
    regenerated region (B8bb24fad16). One both sides changed is merged (B-pinsregen-premerge-code)."""
    if theirs and ours == base:
        return theirs
    if ours and theirs and base != theirs != ours:
        return _merge_block(ours, base, theirs)
    return ours or theirs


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


def _filled(text: str, sides: tuple[str, str, str]) -> str:
    """The merged prose ``text`` with its holes filled by the blocks of ``sides``, merged. The
    prose is recounted while every block is still out of it: a total is one table's own."""
    blocks = [_blocks(x) for x in sides]
    names = [n for n in dict.fromkeys(n for bs in blocks for n in bs) if _hole(n) in text]
    kept = {n: _block_of(*(bs.get(n, "") for bs in blocks)) for n in names}
    for name in names:
        if all(name in bs for bs in blocks):
            said = [(_holed(x), bs[name]) for x, bs in zip(sides, blocks, strict=True)]
            # of a conflict in the block, the side that `pins regenerate` starts from
            text = _recounted(text, said, take_side(kept[name], "ours"))
    for name in names:
        text = text.replace(_hole(name), kept[name])
    return text


def to_regenerate(text: str) -> bool:
    """Whether a merge left ``text`` a conflict in what ddflow generates."""
    return f"\n{_LAST}" in text


def merge_pin_text(ours: bytes, base: bytes, theirs: bytes) -> tuple[bytes, bool]:
    """(result, conflicted): the pin file's three versions merged. ``conflicted`` is true when
    the result holds conflict markers because of prose, or a generated block's text, both sides
    edited, and when it could not be merged: our side as it was. Binary content keeps our side."""
    files = (ours, base, theirs)
    failed = ours, not any(b"\0" in x for x in files)
    try:
        o, b, t = (x.decode("utf-8") for x in files)
    except UnicodeDecodeError:  # no blocks can be told apart: merge the bytes, conflicts stay
        code, out = _merge_file(files)
        return failed if code < 0 else (out, code > 0)
    if not (_blocks(o) or _blocks(b) or _blocks(t)):
        code, out = _merge_file(files, "--ours")
        return failed if code < 0 else (out, False)
    # merged with plain line ends, which stamps are made of, and written with those most of ours has
    windows = 2 * o.count("\r\n") > o.count("\n")
    o, b, t = (x.replace("\r\n", "\n") for x in (o, b, t))
    code, out = _merge_file(
        tuple(_holed(x).encode() for x in (o, b, t)), "-L", "ours", "-L", "base", "-L", "theirs"
    )  # type: ignore[arg-type]
    if code < 0:
        return failed
    text = out.decode("utf-8", errors="replace")
    if code > 0:
        text = _HUNK.sub(_counts_only, text)
        code = text.count("<<<<<<< ours\n")
    try:
        text = _filled(text, (o, b, t))
    except _Unmergeable:
        return failed
    conflicted = code > 0 or to_regenerate(text)
    return (text.replace("\n", "\r\n") if windows else text).encode(), conflicted


def merge_into(ours: Path, base: Path, theirs: Path) -> bool:
    """The git merge driver's job on the three files it is given: the result replaces ``ours``.
    True when a conflict remains in it: prose, or generated text, that both sides reworded."""
    result, conflicted = merge_pin_text(ours.read_bytes(), base.read_bytes(), theirs.read_bytes())
    ours.write_bytes(result)
    return conflicted
