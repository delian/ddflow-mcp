"""The queue as the review reads it: plain dicts, and a digest per item.

`snapshot` turns a folded `State` into ``{id: item}`` over every live (not removed) item, open
and settled, as the same plain dicts `services.planlint` reads, plus what a review also needs:
``claimed`` (a lease, a worktree, a branch or a pull request: the item is someone's work and a
mechanical change never touches it), ``created_at`` and ``parent``. `digest` hashes the fields a
mechanical change could clobber, so an apply can tell that an item changed since it was planned.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from typing import Any

from ...adapters.digest import content_digest
from ...core.records import WORK_KINDS, Item, State

#: The fields an apply may change or must not race: what `digest` covers.
DIGESTED = ("state", "title", "body", "needs", "globs", "tags", "priority", "parent", "claimed")


def claimed(it: Item) -> bool:
    """Is the item somebody's work: leased, bound to a worktree or branch, or in a pull request?
    The same test `batch.apply` uses to refuse an abandon."""
    return bool(it.lease or it.worktree or it.branch or it.pr)


def plain(it: Item) -> dict[str, Any]:
    return {
        "id": it.id,
        "kind": it.kind,
        "state": it.state,
        "title": it.title,
        "body": it.body,
        "needs": [str(n) for n in it.needs],
        "globs": [str(g) for g in it.globs],
        "tags": [str(t) for t in it.tags],
        "priority": int(it.priority),
        "terminal": it.terminal,
        "parent": it.parent,
        "created_at": it.created_at or "",
        "claimed": claimed(it),
    }


def snapshot(state: State) -> dict[str, dict[str, Any]]:
    """Every live item as a plain dict, keyed by id (settled items stay: reachability walks
    through them)."""
    return {iid: plain(it) for iid, it in state.live_by_id().items()}


def scope(snap: dict[str, dict[str, Any]]) -> list[str]:
    """The ids a review lints: live work items that are not settled, sorted."""
    return sorted(i for i, d in snap.items() if d["kind"] in WORK_KINDS and not d["terminal"])


def digest(item: dict[str, Any]) -> str:
    """A short digest of an item's mutable fields (order of lists is part of it)."""
    raw = json.dumps([item.get(k) for k in DIGESTED], sort_keys=True, default=str)
    return content_digest(raw, length=16)


def graph_digest(snap: dict[str, dict[str, Any]]) -> str:
    """A digest of the dependency GRAPH of every live item (state, needs, parent): what the
    derived waves read. A claim, a lease or a heartbeat does not move it, so a run planned over
    twenty seconds is not refused because another lane claimed something."""
    raw = json.dumps(
        [[i, d["state"], sorted(d["needs"]), d.get("parent", "")] for i, d in sorted(snap.items())],
        default=str,
    )
    return content_digest(raw, length=16)


def digests(snap: dict[str, dict[str, Any]], ids: Iterable[str]) -> dict[str, str]:
    """`digest` of each of ``ids`` ('' for an id the queue no longer has)."""
    return {i: digest(snap[i]) if i in snap else "" for i in sorted(set(ids))}
