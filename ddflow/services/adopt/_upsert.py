"""Inserting or replacing the managed block in a file the project may already own."""

from __future__ import annotations

import re
from pathlib import Path

from ...infra.fsio import NewerContent, RegionError, atomic_write, replace_text
from ._refused import Refused
from ._rules import (
    AGENTS_MD,
    BLOCK,
    CLAUDE_MD,
    CURRENT,
    DUPLICATE,
    LEGACY_BEGIN,
    LEGACY_END,
    STALE,
    _stamped,
    block_body,
    block_edited,
    block_newer,
    block_spans,
    has_legacy_block,
)


def local_edits_path(path: Path) -> Path:
    """Where a hand edit of ``path`` is kept: `<path>.local-edits`, numbered when taken."""
    first = path.with_name(path.name + ".local-edits")
    candidate, n = first, 1
    while candidate.exists():
        n += 1
        candidate = path.with_name(f"{first.name}.{n}")
    return candidate


def _section_body(section: str) -> str:
    """The body of a rendered block (`project_section`): what `Managed.splice` takes."""
    body = block_body(section)
    return section if body is None else body


def _begin_lines(text: str) -> int:
    """How many lines open a managed block, in either grammar (paired or not)."""
    begin = re.compile(BLOCK._region().begin or "")
    return sum(
        1
        for line in text.splitlines()
        if begin.fullmatch(line.removesuffix("\r")) or line.removesuffix("\r") == LEGACY_BEGIN
    )


def _collapse_blocks(path: Path, existing: str, section: str, name: str) -> str:
    """Leave exactly ONE managed block, current, where the first one stood; the others go and
    every byte outside the blocks is kept. A block written at a newer format level is never
    rewritten (REFUSED, nothing changes); a hand-edited stamped one is kept aside first."""
    try:
        spans = block_spans(existing)
    except RegionError as exc:
        return Refused(f"SKIPPED {name}: {exc}; fix the markers and re-run adopt")
    want = _section_body(section)
    edited = False
    for lo, hi in spans:
        chunk = existing[lo:hi]
        try:
            BLOCK.splice(chunk, want)
        except NewerContent as exc:
            return Refused(f"REFUSED {name}: {exc}")
        except RegionError:
            pass  # a legacy block: no stamp to be newer
        edited = edited or (block_edited(chunk) and block_body(chunk) != want)
    text = existing
    for lo, hi in reversed(spans[1:]):
        text = text[:lo] + text[hi:]
    first_lo, first_hi = spans[0]
    # the rendered block keeps the attributes a newer writer added at this format level (what
    # the single-block refresh does), taken from the first stamped block
    block = section if section.endswith("\n") else section + "\n"
    for lo, hi in spans:
        if _stamped(existing[lo:hi]):
            block = BLOCK.splice(existing[lo:hi], want)
            break
    text = text[:first_lo] + block + text[first_hi:]
    note = f" (collapsed {len(spans)} blocks into one)"
    if edited:
        aside = local_edits_path(path)
        atomic_write(aside, path.read_bytes())
        note += f" (your edits are kept in {aside.name})"
    replace_text(path, text)
    return f"updated the managed block in {name}{note}"


def _upsert_block(path: Path, section: str, label: str = "") -> str:
    """Insert or replace the managed block, leaving the rest of the file untouched. Messages
    name the file ``label`` (its project path), else its bare name."""
    name = label or path.name
    try:
        existing = path.read_text("utf-8") if path.exists() else ""
    except UnicodeDecodeError:
        return Refused(
            f"SKIPPED {name}: it is not UTF-8 text, so ddflow cannot place its block "
            f"in it safely; convert it to UTF-8 and re-run adopt"
        )
    if _begin_lines(existing) > 1:
        return _collapse_blocks(path, existing, section, name)
    try:
        owned = BLOCK.owns(existing)
    except RegionError as exc:
        return Refused(f"SKIPPED {name}: {exc}; fix the markers and re-run adopt")
    if owned:
        edited = block_edited(existing) and block_body(existing) != _section_body(section)
        try:
            updated = BLOCK.splice(existing, _section_body(section))
        except NewerContent as exc:
            return Refused(f"REFUSED {name}: {exc}")
        note = ""
        if edited:  # a hand edit inside the block: kept, not lost
            aside = local_edits_path(path)
            atomic_write(aside, path.read_bytes())
            note = f" (your edits are kept in {aside.name})"
        replace_text(path, updated)
        return f"updated the managed block in {name}{note}"
    if LEGACY_BEGIN in existing and LEGACY_END in existing and not has_legacy_block(existing):
        return Refused(
            f"SKIPPED {name}: the legacy block markers are reversed; fix them and re-run adopt"
        )
    if has_legacy_block(existing):
        head = existing[: existing.index(LEGACY_BEGIN)]
        tail = existing[existing.index(LEGACY_END) + len(LEGACY_END) :]
        replace_text(path, head + section.strip() + tail)
        return f"updated the managed block in {name}"
    prefix = existing.rstrip() + "\n\n" if existing.strip() else f"# {path.parent.name}\n\n"
    replace_text(path, prefix + section.strip() + "\n")
    return f"{'appended to' if existing.strip() else 'created'} {name}"


# -- CLAUDE.md ------------------------------------------------------------
#
# `CLAUDE.md`: a short file that imports `AGENTS.md`, where the managed block is (D-ai-import).
#
# Claude Code reads `AGENTS.md` by itself only while no `CLAUDE.md` exists, and it follows an
# `@AGENTS.md` import in one (https://code.claude.com/docs/en/memory#agents-md). A `CLAUDE.md` of a
# person's own that does not import it gets the block, as it always did: whether Claude Code sees
# their `AGENTS.md` is theirs to decide.

IMPORT = f"@{AGENTS_MD}"

#: What to do with the file: nothing, take the block out, write the import, or keep the block in it.
AS_IS, DROP, CREATE, CONVERT, KEEP = "as_is", "drop", "create", "convert", "keep"

_IMPORT = re.compile(rf"(?<!\S)@(?:\./)?{re.escape(AGENTS_MD)}(?!\S)")
#: Where Claude Code follows no import: a comment, a fenced block (one left open runs to the end), a code
#: span, which ends with its paragraph.
_INERT = re.compile(
    r"<!--.*?(?:-->|\Z)"
    r"|<(?P<tag>pre|code|script|style|textarea)(?:\s[^>]*)?>.*?(?:</(?P=tag)>|\Z)"
    r"|^ {0,3}(?P<fence>`{3,}|~{3,}).*?(?:^ {0,3}(?P=fence)[`~]*[ \t]*$|\Z)"
    r"|(?P<ticks>`+)(?!`)(?:(?!\n[ \t]*\n).)*?(?<!`)(?P=ticks)(?!`)",
    re.DOTALL | re.MULTILINE | re.IGNORECASE,
)


def _imports_source(text: str) -> bool:
    """Whether ``text`` surely imports `AGENTS.md`. An import after four spaces or a tab, anywhere on its
    line, may be code (in a list, in a quote) and is not relied on: taking code for an import would
    leave the rules unread, the other mistake only repeats them."""
    return any(
        not re.search(r" {4}|\t", line[: found.start()])
        for line in _INERT.sub("\0", text).splitlines()
        for found in _IMPORT.finditer(line)
    )


def _outside(text: str) -> str:
    """``text`` without its managed blocks."""
    for lo, hi in reversed(block_spans(text)):
        text = text[:lo] + text[hi:]
    return text


def _title(path: Path) -> str:
    return f"# {path.parent.name}"


def _importing(path: Path) -> str:
    return f"{_title(path)}\n\n{IMPORT}\n"


def plan_claude_md(path: Path) -> str:
    """Which of the five ``path`` needs. KEEP whenever anything is unusual: unreadable, one file with
    `AGENTS.md`, broken markers, or a block a newer ddflow wrote."""
    source = path.with_name(AGENTS_MD)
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
    if _imports_source(mine):
        return DROP if mine != text else AS_IS
    # Nothing beside ddflow's own block but the title adopt writes (the operator, Qbf8ca7d142)
    return CONVERT if mine.strip() in ("", _title(path)) else KEEP


def claude_md_state(path: Path, state: str) -> str:
    """What `rules_status` says of ``path``, whose block alone would be ``state``: a file that imports
    `AGENTS.md` needs no block, and one the next refresh rewrites is behind."""
    todo = plan_claude_md(path)
    if todo == AS_IS:
        return CURRENT
    return STALE if todo in (DROP, CONVERT) and state != DUPLICATE else state


def _source_holds_the_block(path: Path) -> bool:
    try:
        return BLOCK.owns(path.with_name(AGENTS_MD).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, RegionError):
        return False


def write_claude_md(path: Path, section: str) -> str:
    """Bring ``path`` up to date, after `AGENTS.md` was written: without a block there, the block
    belongs here."""
    todo = plan_claude_md(path) if _source_holds_the_block(path) else KEEP
    if todo == KEEP:
        return _upsert_block(path, section, CLAUDE_MD)
    if todo == AS_IS:
        return f"{CLAUDE_MD} imports {AGENTS_MD}, which holds the managed block"
    if todo == CREATE:
        replace_text(path, _importing(path))
        return f"created {CLAUDE_MD}: it imports {AGENTS_MD}"
    text, note = path.read_text(encoding="utf-8"), ""
    if any(block_edited(text[lo:hi]) for lo, hi in block_spans(text)):  # kept, not lost
        aside = local_edits_path(path)
        atomic_write(aside, path.read_bytes())
        note = f" (your edits are kept in {aside.name})"
    if todo == CONVERT:
        replace_text(path, _importing(path))
        return f"rewrote {CLAUDE_MD}: it imports {AGENTS_MD}{note}"
    replace_text(path, _outside(text))
    return (
        f"removed the managed block from {CLAUDE_MD}: it imports {AGENTS_MD}, which holds it{note}"
    )


def write_rules_file(path: Path, section: str) -> str:
    """Bring `AGENTS.md` or `CLAUDE.md` up to date; `AGENTS.md` goes first."""
    if path.name == CLAUDE_MD:
        return write_claude_md(path, section)
    return _upsert_block(path, section, path.name)
