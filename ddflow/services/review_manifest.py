"""A manifest of the WHOLE change, carried by every review chunk.

A diff is reviewed one chunk at a time, so a reviewer raised findings the rest of the
change answered ('no templates, no README rows' while the templates were in another
chunk; 'nothing adds the guard' on a chunk that only deleted a shard). Each chunk's
prompt now lists every changed file with its added/removed lines and a one-line summary,
marks the files this chunk holds, names the new files and the files left out of review
([review].exclude_globs), so a fact that lives in a sibling chunk can be checked.
"""

from __future__ import annotations

import re

from ..core import unidiff

#: Names a one-line summary lists at most.
_NAMES = 4
_DEF_RE = re.compile(r"^\+\s*(?:async\s+)?(?:def|class)\s+(\w+)")
_HEAD_RE = re.compile(r"^\+(#{1,4})\s+(.{1,60})$")


def _summary(fd: unidiff.FileDiff, section: str) -> str:
    if fd.old is None:
        kind = "new file"
    elif fd.new is None:
        kind = "deleted"
    elif fd.old != fd.new:
        kind = f"renamed from {fd.old}"
    else:
        kind = "modified"
    names: list[str] = []
    for ln in section.split("\n"):
        m = _DEF_RE.match(ln) or _HEAD_RE.match(ln)
        if m:
            names.append(m.group(m.lastindex).strip())
    uniq = list(dict.fromkeys(names))
    shown = ", ".join(uniq[:_NAMES]) + (
        f" and {len(uniq) - _NAMES} more" if len(uniq) > _NAMES else ""
    )
    return f"{kind}; adds {shown}" if shown else kind


def _counts(section: str) -> tuple[int, int]:
    body = section.split("\n@@", 1)[1] if "\n@@" in section else ""
    lines = body.split("\n")
    # `body` starts at the first hunk, so a "+++"/"---" line is content (`++i;`, a YAML
    # `---` removed), never a file header.
    return (
        sum(1 for ln in lines if ln.startswith("+")),
        sum(1 for ln in lines if ln.startswith("-")),
    )


def _names(paths: list[str], cap: int) -> str:
    """The first ``cap`` names, then how many more."""
    more = f" and {len(paths) - cap} more" if len(paths) > cap else ""
    return ", ".join(paths[:cap]) + more


def first(lines: list[str], cap: int, what: str, total: int = 0) -> list[str]:
    """The first ``cap`` lines, then how many more of the ``total`` (default: of ``lines``) there are;
    none at all when ``cap`` is 0."""
    left = (total or len(lines)) - cap
    more = [f"- ... and {left} more {what}(s)"] if cap and left > 0 else []
    return [*lines[:cap], *more]


def _rows(rows: list[tuple[unidiff.FileDiff, str]], cap: int) -> list[str]:
    """One line for each of the first ``cap`` files, then how many more."""
    lines = []
    for fd, sec in rows[:cap]:
        add, rem = _counts(sec)
        lines.append(f"- {fd.path} (+{add} -{rem}): {_summary(fd, sec)}")
    return first(lines, cap, "file", len(rows))


def build(
    diff: str,
    excluded: list[str] | None = None,
    max_files: int = 40,
    *,
    followup: bool = False,
) -> str:
    """The manifest text for ``diff`` (the whole change, as sent to the reviewers; of a
    ``followup`` only what is new); "" when it has no files. ``max_files`` caps the rows (0 = no manifest); the rest are
    counted, never silently dropped."""
    if max_files <= 0:
        return ""
    rows = [(unidiff.parse_section(s), s) for s in unidiff.sections(diff)]
    if not rows:
        return ""
    what = (
        f"This follow-up: {len(rows)} file(s)"
        if followup
        else f"Change: {len(rows)} file(s) in all"
    )
    out = [f"{what}, sent to you in separate parts.", *_rows(rows, max_files)]
    new = [fd.path for fd, _s in rows if fd.old is None]
    out.append("New files: " + (_names(new, max_files) if new else "none"))
    if excluded:
        out.append("Left out of review (generated or pinned files): " + _names(excluded, max_files))
    return "\n".join(out)


def for_review(diff: str, skipped, cfg, *, followup: bool = False) -> str:
    """The manifest `ddflow review` sends: the diff, what [review].exclude_globs left
    out (``skipped``, a ``review_exclude.Excluded``) and [review].manifest_max_files."""
    left_out = [p for p, _n in skipped.files]
    return build(diff, left_out, cfg.review.manifest_max_files, followup=followup)


def reviewed_before(whole: str, diff: str, max_files: int) -> list[str]:
    """The files of the ``whole`` change that a follow-up's ``diff`` does not hold as they are
    there: how many, and up to ``max_files`` of them described as in the manifest."""
    sent = set(unidiff.sections(diff))
    rows = [(unidiff.parse_section(s), s) for s in unidiff.sections(whole) if s not in sent]
    if not rows:
        return []
    return [f"Files reviewed before, {len(rows)} file(s) of the change:", *_rows(rows, max_files)]
