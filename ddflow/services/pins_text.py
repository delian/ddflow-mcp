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
_SHA = re.compile(r"(?<= sha=)[0-9a-f]+")


def _row(line: str) -> str:
    """What a generated line is about: a table row's first cell, else the line less its counts."""
    return line[1:].partition("|")[0].strip() if line.startswith("|") else _DIGITS.sub("#", line)


def _recounted(text: str, was: str, now: str) -> str:
    """``text`` with each stated count of the rows of block ``was`` made that of ``now``."""
    had, has = (str(len(re.findall(r"^\| `", b, re.M))) for b in (was, now))
    return _DIGITS.sub(lambda m: has if m[0] == had else m[0], text)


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
    (head, o), (_, b), (_, t) = (x.split("\n", 1) for x in (ours, base, theirs))
    flags = ("--diff3", "-L", "ours", "-L", "base", "-L", "theirs")
    code, out = _merge_file((o.encode(), b.encode(), t.encode()), *flags)
    if code < 0:
        return ours
    rest = _HUNK3.sub(_rows_of_both, out.decode("utf-8", errors="replace") + "\n")[:-1]
    rest = _recounted(rest, ours, rest)
    body = rest.rsplit("\n", 1)[0]
    return _SHA.sub(lambda m: content_digest(body, length=len(m[0])), head) + "\n" + rest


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
    # A block OUR side still holds at its base content while the INCOMING side changed it is
    # carried over from the incoming side: a `git merge main` in a linked worktree must not
    # silently drop main's regenerated region (B8bb24fad16). One both sides changed is merged
    # (B-pinsregen-premerge-code); one with no common base keeps our side.
    kept: dict[str, str] = {}
    for name in set(b_blocks) | set(t_blocks) | set(o_blocks):
        if (
            name in t_blocks
            and o_blocks.get(name) == b_blocks.get(name)
            and t_blocks[name] != b_blocks.get(name)
        ):
            kept[name] = t_blocks[name]
        elif name in o_blocks and name in t_blocks and name in b_blocks:
            same = o_blocks[name] == t_blocks[name] or t_blocks[name] == b_blocks[name]
            kept[name] = o_blocks[name]
            if not same:
                kept[name] = _merge_block(o_blocks[name], b_blocks[name], t_blocks[name])
                text = _recounted(text, o_blocks[name], kept[name])
        elif name in o_blocks:
            kept[name] = o_blocks[name]
        elif name in t_blocks:
            kept[name] = t_blocks[name]
        else:
            kept[name] = b_blocks[name]
    for name, block in kept.items():
        text = text.replace(_hole(name), block)
    return text.encode(), code > 0


def merge_into(ours: Path, base: Path, theirs: Path) -> bool:
    """The git merge driver's job on the three files it is given: the result replaces ``ours``.
    True when a prose conflict remains in it."""
    result, conflicted = merge_pin_text(ours.read_bytes(), base.read_bytes(), theirs.read_bytes())
    ours.write_bytes(result)
    return conflicted
