"""Files a reviewer is never sent (`[review].exclude_globs`): generated and pinned text.

A re-pinned golden transcript turned a 3 KB knob change into an 11-chunk review. The
files `pins.toml` owns are regenerated, never read, so the diff the reviewers get leaves
them out -- and the output says how many files and bytes it left out, so a skipped file
is never silent.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..config_sections.review import GENERATED_EXCLUDE_DEFAULTS
from ..core import globs, unidiff
from . import pins
from . import pins_evidence as PE

#: How many excluded paths the one-line summary names.
NAMED = 5

#: Canonical dependency-lock artifacts, matched like the generated defaults: the lockfile
#: class the completion waiver recognizes (B-lockfile-only-item-cannot-complete). Kept
#: apart from `GENERATED_EXCLUDE_DEFAULTS` -- these are what a lockfile-only change IS,
#: not what `[review].exclude_globs` ships as its default, so recognizing them never
#: changes what a default config leaves out of a review. `uv.lock` is NOT listed here:
#: it lives in the shipped defaults, which `excluded_outright` unions with this list.
LOCKFILES = [
    "poetry.lock",
    "package-lock.json",
    "yarn.lock",
    "pnpm-lock.yaml",
    "Cargo.lock",
    "go.sum",
    "Pipfile.lock",
    "pdm.lock",
    "Gemfile.lock",
    "composer.lock",
    "mix.lock",
    "flake.lock",
    "gradle.lockfile",
]


@dataclass
class Excluded:
    """What was left out of a diff: (path, bytes) per file."""

    files: list[tuple[str, int]] = field(default_factory=list)
    #: The pin files among them, with what changed in each (PIN-snapshot-policy): the diff a
    #: re-record made is part of what a reviewer judges, though the generated text is not sent.
    pins: list[PE.FileDiff] = field(default_factory=list)

    @property
    def bytes(self) -> int:
        return sum(n for _p, n in self.files)

    def line(self) -> str:
        names = ", ".join(p for p, _n in self.files[:NAMED])
        more = f" and {len(self.files) - NAMED} more" if len(self.files) > NAMED else ""
        return (
            f"excluded from review ([review].exclude_globs / pin files): {len(self.files)} "
            f"file(s), {self.bytes} bytes -- {names}{more}"
        )

    def empty_note(self) -> str:
        if not self.files:
            return ""
        names = ", ".join(p for p, _n in self.files[:NAMED])
        more = f" and {len(self.files) - NAMED} more" if len(self.files) > NAMED else ""
        return f" after leaving out {len(self.files)} excluded file(s): {names}{more}"

    def pin_block(self, cfg: Any) -> str:
        """The bounded summary of the pin files' changes ("" when none, or switched off by
        `[review].pin_evidence`): the diffstat per file and the first changed lines."""
        if not self.pins or not cfg.review.pin_evidence:
            return ""
        lines = PE.diff_lines(
            PE.Preview(tuple(self.pins)),
            max_lines=cfg.pins.evidence_lines,
            chars=cfg.approvals.reason_chars,
            max_files=cfg.pins.evidence_files,
        )
        return (
            "Pin files re-recorded by this change (generated text, not sent in full; this is "
            "what changed in them, judge whether a regression was blessed):\n" + "\n".join(lines)
        )

    def with_pins(self, context: str, cfg: Any) -> str:
        """``context`` plus the pin summary, for the reviewers' prompt."""
        block = self.pin_block(cfg)
        return f"{context}\n\n{block}" if block and context else block or context

    def evidence(self) -> dict[str, Any]:
        return {
            "excluded_files": len(self.files),
            "excluded_bytes": self.bytes,
            "excluded_paths": [p for p, _n in self.files],
        }


TAG = "review-exclude:"
NONE = "none"


def patterns(
    cfg: Any,
    repo: Path,
    tags: list[str] | None = None,
    exclude: str = "",
    include_pinned: bool = False,
) -> tuple[list[str], list[str]]:
    """(globs, pinned paths) for one review. The globs come from, in order: this run's
    ``exclude`` (comma-separated; ``none`` leaves out nothing), the item's
    ``review-exclude:<glob>`` tags, else `[review].exclude_globs`. The pinned paths are
    the files `pins.toml` owns, unless `[review].exclude_pin_files` is off or this run
    asked for ``include_pinned``."""
    pinned = []
    if cfg.review.exclude_pin_files and not include_pinned:
        pinned = pins.pin_files(repo, cfg)
    if exclude.strip():
        given = [g.strip() for g in exclude.split(",") if g.strip()]
        return ([] if given == [NONE] else given), pinned
    tagged = [t[len(TAG) :] for t in tags or [] if t.startswith(TAG) and t[len(TAG) :]]
    return (tagged or list(cfg.review.exclude_globs or [])), pinned


def _hit(path: str, pats: list[str], pinned: list[str]) -> bool:
    for g in pats:
        if globs.match(path, g, bare_any_depth=True):
            return True
        # A literal directory glob `dir/*` leaves out the whole subtree, like `dir/**`:
        # git's `*` stops at `/`, so `ddflow/templates/upgrade/unreleased/*` read as
        # "did not apply" to a nested fragment (Be05960132b). Only a non-empty concrete
        # directory prefix recurses -- `*/*` still names one level under any directory,
        # and `/*` (or `//*`) still names the root level, not everything below it.
        if g.endswith("/*"):
            d = g[:-2].lstrip("/")
            if (
                d
                and not any(c in d for c in "*?[")
                and globs.match(path, d + "/**", bare_any_depth=True)
            ):
                return True
    # A pin file is an exact path (or a directory), never an any-depth pattern.
    return any(path == f or (f.endswith("/") and path.startswith(f)) for f in pinned)


def excluded_outright(cfg: Any, repo: Path, paths: list[str]) -> bool:
    """Is every path of ``paths`` (non-empty) the GENERATED class? -- the shipped
    generated patterns (`GENERATED_EXCLUDE_DEFAULTS`: lockfiles, golden snapshots,
    transcripts), a canonical dependency-lock artifact (`LOCKFILES`), or a file
    `pins.toml` owns (regenerated, never read). A project's OWN exclusion pattern (a
    privacy exclusion like `*.pem`) that swallows the whole diff is deliberately NOT the
    class: hiding content from reviewers never waives the reviewer-independence rule. The
    REVIEW RUN's own behavior (tag-scoped or ad-hoc exclusions the config does not carry)
    is left to the reviewer-independence rule and the recorded gate outcomes -- this
    predicate is only the class membership the completion waiver reads, guarded by
    `reviewer_ran` (B-lockfile-only-item-cannot-complete)."""
    if not paths:
        return False
    _pats, pinned = patterns(cfg, repo)
    return all(
        any(
            globs.match(p, g, bare_any_depth=True)
            for g in (*GENERATED_EXCLUDE_DEFAULTS, *LOCKFILES)
        )
        or _hit(p, [], pinned)
        for p in paths
    )


def filter_diff(
    diff: str, pats: list[str], pinned: list[str] | None = None
) -> tuple[str, Excluded]:
    """``diff`` without the sections whose file matches a pattern, and what was dropped."""
    gone = Excluded()
    pinned = pinned or []
    if not pats and not pinned:
        return diff, gone
    kept: list[str] = []
    for section in unidiff.sections(diff):
        fd = unidiff.parse_section(section)
        # A rename out of a pinned tree still has a side worth reading: only a section
        # whose every path is excluded goes.
        if all(_hit(p, pats, pinned) for p in fd.paths):
            gone.files.append((fd.path, len(section.encode("utf-8", "replace"))))
            # a path the operator or the item EXCLUDED on purpose (privacy) is never quoted:
            # only the shipped generated patterns and pin ownership leave a summary
            private = [g for g in pats if g not in GENERATED_EXCLUDE_DEFAULTS]
            if all(_hit(p, [], pinned) and not _hit(p, private, []) for p in fd.paths):
                gone.pins.append(_pin_change(fd.path, section))
        else:
            kept.append(section)
    if not gone.files:
        return diff, gone
    return "".join(kept), gone


def _pin_change(path: str, section: str) -> PE.FileDiff:
    """What one pin file's diff section changed: the +/- lines of its hunks (the file headers
    are not content), counted, the lines kept for the bounded summary."""
    _head, sep, body = section.partition("\n@@")
    if not sep:
        return PE.FileDiff(path, 0, 0, (), "binary or mode change")
    lines = [ln for ln in body.split("\n") if ln and ln[0] in "+-"]
    return PE.FileDiff(
        path,
        sum(1 for ln in lines if ln[0] == "+"),
        sum(1 for ln in lines if ln[0] == "-"),
        tuple(lines),
    )


def apply(diff, cfg, repo, say, evidence, tags=None, exclude="", include_pinned=False):
    """(diff, evidence, gone): the diff reviewers get, the evidence with what was left out,
    and the exclusions; one line says so when anything was.

    The exclusion is NEVER relaxed to keep a review possible: a diff it empties entirely
    is still dropped (its content may be a secret the project excluded, not noise), and
    the caller records the review UNAVAILABLE naming the files (B-lockfile-only-item-
    cannot-complete)."""
    if not diff.strip():
        return diff, evidence, Excluded()
    kept, gone = filter_diff(diff, *patterns(cfg, repo, tags, exclude, include_pinned))
    evidence = {"excluded_paths": [], **(evidence or {})}
    if gone.files:
        say(gone.line())
        evidence = {**(evidence or {}), **gone.evidence()}
    return kept, evidence, gone
