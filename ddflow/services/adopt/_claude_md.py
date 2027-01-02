"""`CLAUDE.md`: a short file that imports `AGENTS.md`, where the managed block is (D-ai-import).

Claude Code reads `AGENTS.md` by itself only while no `CLAUDE.md` exists, and it follows an
`@AGENTS.md` import in one (https://code.claude.com/docs/en/memory#agents-md). A `CLAUDE.md` of a
person's own that does not import it gets the block, as it always did: whether Claude Code sees
their `AGENTS.md` is theirs to decide.
"""

from __future__ import annotations

import re
from pathlib import Path

from ...infra.fsio import RegionError, atomic_write, replace_text
from ._rules import BLOCK, CURRENT, DUPLICATE, STALE, block_edited, block_newer, block_spans
from ._upsert import _upsert_block, local_edits_path

NAME, SOURCE = "CLAUDE.md", "AGENTS.md"
IMPORT = f"@{SOURCE}"

#: What to do with the file: nothing, take the block out, write the import, or keep the block in it.
AS_IS, DROP, CREATE, CONVERT, KEEP = "as_is", "drop", "create", "convert", "keep"

_IMPORT = re.compile(rf"(?<!\S)@(?:\./)?{re.escape(SOURCE)}(?!\S)")
#: Where Claude Code follows no import: a comment, a fenced block (one left open runs to the end), a code
#: span, which ends with its paragraph.
_INERT = re.compile(
    r"<!--.*?-->|^ {0,3}(`{3,}|~{3,}).*?(?:^ {0,3}\1[`~]*[ \t]*$|\Z)|(`+)(?!`)(?:(?!\n[ \t]*\n).)*?(?<!`)\2(?!`)",
    re.DOTALL | re.MULTILINE,
)


_LIST_ITEM = re.compile(r" {0,3}(?:[-*+]|\d{1,9}[.)])\s")


def _imports_source(text: str) -> bool:
    """Whether Claude Code follows an import of `AGENTS.md` in ``text``. An indented line after a blank
    one is code, unless it goes on with a list."""
    blank = code = listed = False
    for line in _INERT.sub("", text).splitlines():
        indented = line.startswith(("    ", "\t"))
        if line.strip() and not indented:
            listed = bool(_LIST_ITEM.match(line)) or (listed and not blank)
        code = indented and not listed and (blank or code)
        blank = not line.strip()
        if not code and _IMPORT.search(line):
            return True
    return False


def _outside(text: str) -> str:
    """``text`` without its managed blocks."""
    for lo, hi in reversed(block_spans(text)):
        text = text[:lo] + text[hi:]
    return text


def _title(path: Path) -> str:
    return f"# {path.parent.name}"


def plan_claude_md(path: Path) -> str:
    """Which of the five ``path`` needs. KEEP whenever anything is unusual: unreadable, one file with
    `AGENTS.md`, broken markers, or a block a newer ddflow wrote."""
    source = path.with_name(SOURCE)
    if not path.exists():
        return CREATE
    try:
        if source.exists() and path.samefile(source):
            return KEEP
        text = path.read_text(encoding="utf-8")
        mine = _outside(text)
        newer = any(block_newer(text[lo:hi]) for lo, hi in block_spans(text))
    except (OSError, UnicodeDecodeError, RegionError):
        return KEEP
    if newer:
        return KEEP
    held = mine != text
    if _imports_source(mine):
        return DROP if held else AS_IS
    return CONVERT if _untouched(path, text, mine) else KEEP


def _untouched(path: Path, text: str, mine: str) -> bool:
    """Proven to be what an older adopt wrote: one block whose digest still fits its words, and
    nothing beside it but the title adopt gave the file."""
    if len(block_spans(text)) != 1 or mine.strip() not in ("", _title(path)):
        return False
    return BLOCK.stamp(text) is not None and BLOCK.state(text) in ("current", "older")


def claude_md_state(path: Path, state: str) -> str:
    """What `rules_status` says of ``path``, whose block alone would be ``state``: a file that imports
    `AGENTS.md` needs no block, and one the next refresh rewrites is behind."""
    todo = plan_claude_md(path)
    if todo == AS_IS:
        return CURRENT
    return STALE if todo in (DROP, CONVERT) and state != DUPLICATE else state


def _source_holds_the_block(path: Path) -> bool:
    try:
        return BLOCK.owns(path.with_name(SOURCE).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, RegionError):
        return False


def write_claude_md(path: Path, section: str) -> str:
    """Bring ``path`` up to date, after `AGENTS.md` was written: without a block there, the block
    belongs here."""
    todo = plan_claude_md(path) if _source_holds_the_block(path) else KEEP
    if todo == KEEP:
        return _upsert_block(path, section, NAME)
    if todo == AS_IS:
        return f"{NAME} imports {SOURCE}, which holds the managed block"
    if todo in (CREATE, CONVERT):
        replace_text(path, f"{_title(path)}\n\n{IMPORT}\n")
        return f"{'created' if todo == CREATE else 'rewrote'} {NAME}: it imports {SOURCE}"
    text, note = path.read_text(encoding="utf-8"), ""
    if block_edited(text):  # a hand edit inside the block: kept, not lost
        aside = local_edits_path(path)
        atomic_write(aside, path.read_bytes())
        note = f" (your edits are kept in {aside.name})"
    replace_text(path, _outside(text))
    return f"removed the managed block from {NAME}: it imports {SOURCE}, which holds it{note}"


def write_rules_file(path: Path, section: str) -> str:
    """Bring `AGENTS.md` or `CLAUDE.md` up to date; `AGENTS.md` goes first."""
    if path.name == NAME:
        return write_claude_md(path, section)
    return _upsert_block(path, section, path.name)
