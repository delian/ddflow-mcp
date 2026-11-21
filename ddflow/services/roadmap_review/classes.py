"""What a roadmap-review finding is, and which findings may be applied without asking.

The operator's decision (D-roadmap-review-modes, 2026-11-21) is a CLOSED allow-list. Four
MECHANICAL classes may be applied automatically, under a snapshot and with an exact rollback:

* ``stale_needs``      a `needs` naming an item that is done, abandoned or gone;
* ``wave_restamp``     the derived `wave:N` tag of an incomplete task is out of date;
* ``moved_globs``      a glob naming a path a recorded rename moved;
* ``exact_duplicate``  an exact duplicate of an OLDER open, unclaimed task, abandoned with its
                       dependents re-pointed to the older one.

Everything else changes intent (abandoning a plausible task, combining, a new dependency, a
rewritten description, retargeting a phase, closing a bug) and is only ever a PROPOSAL for the
operator. Configuration may NARROW the allow-list (`effective`), never extend it: a kind that is
not in `MECHANICAL` cannot be made mechanical by any setting. The class of a finding is decided
here, by its kind, so a detector cannot promote its own output.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from ...adapters.digest import content_digest

#: The allow-list, in the order a mechanical apply performs it (dependency fixes first; the wave
#: restamp last, because waves derive from the graph the earlier classes change).
MECHANICAL: tuple[str, ...] = ("stale_needs", "moved_globs", "exact_duplicate", "wave_restamp")

CLS_MECHANICAL = "mechanical"
CLS_PROPOSAL = "proposal"
#: A finding that would be mechanical but must not be applied now (the item is claimed or has an
#: unmerged branch): listed with the reason, nothing to approve, retried by the next review.
CLS_SKIPPED = "skipped"
CLASSES = (CLS_MECHANICAL, CLS_PROPOSAL, CLS_SKIPPED)


def effective(configured: Iterable[str] | None) -> tuple[str, ...]:
    """The allow-list in force: ``configured`` narrowed to `MECHANICAL` (an unknown name is
    dropped, never honoured); None means all of it."""
    if configured is None:
        return MECHANICAL
    want = set(configured)
    return tuple(k for k in MECHANICAL if k in want)


def key_of(kind: str, ids: Iterable[str], op: dict[str, Any] | None) -> str:
    """The key of a finding from its parts (a findings FILE is checked by the same function)."""
    raw = json.dumps([kind, list(ids), op], sort_keys=True, default=str)
    return content_digest(raw, length=12)


@dataclass(frozen=True)
class Finding:
    """One thing the review found. ``op`` is the change that WOULD be made (a plain dict the
    apply step reads; None for a finding that only reports); ``evidence`` says why (a commit, a
    state, an id: never "it is old")."""

    kind: str
    cls: str
    ids: tuple[str, ...]
    detail: str
    evidence: str = ""
    op: dict[str, Any] | None = None
    #: Why a would-be mechanical finding is skipped (cls == skipped), else "".
    skipped: str = field(default="", compare=False)

    def __post_init__(self) -> None:
        """The invariant the module promises, enforced by the type: a finding's class is one of
        `CLASSES`, and a kind that is not on the allow-list can never be built as mechanical."""
        if self.cls not in CLASSES:
            raise ValueError(f"finding class {self.cls!r} is not one of {CLASSES}")
        if self.cls == CLS_MECHANICAL and self.kind not in MECHANICAL:
            raise ValueError(f"{self.kind!r} is not on the mechanical allow-list {MECHANICAL}")

    @property
    def key(self) -> str:
        """A stable key: the same finding on two runs has the same key, which is what dedupes a
        proposal against an open one and ties an apply to the finding it planned."""
        return key_of(self.kind, self.ids, self.op)

    def as_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {
            "key": self.key,
            "kind": self.kind,
            "class": self.cls,
            "ids": list(self.ids),
            "detail": self.detail,
            "evidence": self.evidence,
            "op": self.op,
        }
        if self.skipped:
            d["skipped"] = self.skipped
        return d


def classify(kind: str, allowed: tuple[str, ...] = MECHANICAL) -> str:
    """`mechanical` for a kind on the (narrowed) allow-list, else `proposal`. The ONE place that
    decides: a detector passes its kind and gets the class."""
    return CLS_MECHANICAL if kind in allowed and kind in MECHANICAL else CLS_PROPOSAL
