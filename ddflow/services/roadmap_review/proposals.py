"""The roadmap review's proposals are records of the existing `proposal` kind (decision
D-roadmap-review-modes): type `task`, `target` the item, and a tag `rrkey:<finding key>` that
makes one finding recognisable on a later run, so the same finding is never filed twice while it
is still open. This module is the READ side (`open_keys`); filing is `apply`'s.
"""

from __future__ import annotations

from typing import Any

#: The proposal record kind (`templates/kinds/proposal.toml`) and the tag that carries a key.
KIND = "proposal"
KEY_TAG = "rrkey:"


def key_of_tags(tags: Any) -> str:
    """The finding key a proposal's tags carry, or ''."""
    for t in tags if isinstance(tags, (list, tuple)) else ():
        if isinstance(t, str) and t.startswith(KEY_TAG):
            return t[len(KEY_TAG) :]
    return ""


def open_keys(state) -> set[str]:
    """The finding keys of every proposal still open: a live record whose `state` is open (or
    unset). An accepted, rejected or expired one is decided: the finding may be proposed anew."""
    out: set[str] = set()
    for rec in state.defs.values():
        if rec.kind != KIND or not rec.live:
            continue
        if rec.fields.get("state", "open") not in ("open", ""):
            continue
        key = key_of_tags(rec.fields.get("tags"))
        if key:
            out.add(key)
    return out
