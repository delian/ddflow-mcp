"""Task freshness: how far the code has moved from what a task describes (RR-freshness).

A task is written against the code as it was. `measure` compares the base NOW with where it stood
when the task was filed or last reviewed, and reports what could make the description wrong: commits
touching its files, decisions that govern them added or superseded, files renamed or deleted, and
items its text names that finished since. It uses the one drift calculation (`services.drift`), never
its own git. `text_of` says it in one paragraph and names the three ways to settle a drifted task.

The filing and a description edit carry the commit they were written against (`written_at`,
`services.intent.written_at`): when the newest review is one of them and it recorded that commit,
the measure starts there (``how`` "recorded"). Only a write that recorded none (an older ddflow, or
git could not say) is looked up by its time, which a history rewrite or a clock skew moves.

"Reviewed" is the NEWEST of: the filing, an edit of the body or globs (the description was rewritten
against the code of that day) and a new `fresh:<sha>` tag (an explicit stamp: the base sha the reader
looked at). A stamp that is a tag needs no new
event kind: `ddflow update ITEM --add-tags fresh:<sha>` is the refresh.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..core.globs import inside
from ..core.records.items import DESCRIPTION, written_at_of
from ..infra import worktree as W
from . import drift as D

TAG = "fresh:"
#: How many file names the text lists before "+N".
NAMED = 4
_WORD = re.compile(r"[A-Za-z][A-Za-z0-9._/-]{2,}")


@dataclass(frozen=True)
class Freshness:
    item: str
    base: str
    #: The base sha the task is measured from ("" = unknown: nothing is claimed about drift).
    since: str
    #: Where that stamp came from: "recorded" (the commit the filing or the last description edit
    #: recorded), "filed" or "edit" (that write recorded none: looked up by its time), "tag" (a
    #: review event) or "stamp" (a tag whose event is not in the log: an imported item).
    how: str
    #: The base's tip now: what a CONFIRMED refresh stamps.
    tip: str = ""
    commits: int = 0
    touching: int = 0
    files: tuple[str, ...] = ()
    decisions: tuple[str, ...] = ()
    moved: tuple[tuple[str, str], ...] = ()  # (old path, new path or "deleted")
    finished: tuple[str, ...] = ()
    detail: str = ""
    #: For ``how`` "recorded": which write recorded the commit, "filed" or "edit".
    event: str = ""

    @property
    def drifted(self) -> bool:
        return bool(self.touching or self.decisions or self.moved or self.finished)


def stamp_of(tags: Iterable[str]) -> str:
    """The sha of the newest `fresh:<sha>` tag ("" when none)."""
    found = [t[len(TAG) :] for t in tags if isinstance(t, str) and t.startswith(TAG)]
    return found[-1].strip() if found else ""


#: An add answered onto an existing record (`api._dedupe_extend`): it may widen the globs.
_EXTENDED = "record.extended"


def _may_review(ev: Any) -> bool:
    return str(ev.kind).endswith(".updated") or str(ev.kind) == _EXTENDED


def _describes(ev: Any) -> bool:
    """Did the event rewrite the item's description? An update of a `DESCRIPTION` field; or an add
    answered onto it that widened the globs AND recorded the commit it was written against. An
    extension without that stamp (written by an older ddflow) was never counted as a review,
    and is not now."""
    data = getattr(ev, "data", None) or {}
    if str(ev.kind) == _EXTENDED:
        return "globs" in data and bool(written_at_of(data))
    return str(ev.kind).endswith(".updated") and any(f in data for f in DESCRIPTION)


def _supersedes(at: str, best: str, how: str) -> bool:
    """Does a rewrite of time ``at`` replace the review of time ``best``? A later one does; so
    does one of the SAME instant as the filing or an earlier rewrite, because the fold applies
    it after them and keeps what it wrote. A `fresh:` tag of that instant stays the review."""
    return at > best or (at == best and how != "tag")


def reviewed_at(created_at: str, events: Iterable[Any], item: str) -> tuple[str, str, str]:
    """``(time, how, sha)`` of the last time the task's description was reviewed: the newest of
    its filing, a rewrite of its description (`_describes`; ``how`` "edit"), and the event
    that gave it a new
    `fresh:<sha>` tag (``how`` "tag", with that ``sha``). ``events`` carry ``subject``, ``kind``,
    ``ts``, ``data``."""
    best, how, sha, seen = created_at, "filed", "", ""
    # chronological, and within one instant as the fold applies them, whatever the order
    for ev in sorted(events, key=lambda e: (getattr(e, "ts", ""), _fold_order(e))):
        if getattr(ev, "subject", None) != item or not _may_review(ev):
            continue
        data = getattr(ev, "data", {}) or {}
        stamp = stamp_of(data.get("tags") or ())
        fresh = bool(stamp) and stamp != seen
        if stamp:
            seen = stamp
        if ev.ts > best and fresh:
            best, how, sha = ev.ts, "tag", stamp
        elif _describes(ev) and _supersedes(ev.ts, best, how):
            best, how, sha = ev.ts, "edit", ""
    return best, how, sha


def named_finished(body: str, state: Any, item: str, since_at: str) -> tuple[str, ...]:
    """Items the description names (by id) that were completed after ``since_at``."""
    out: list[str] = []
    for word in dict.fromkeys(_WORD.findall(body or "")):
        it = state.items.get(word)
        if it is None or word == item or it.removed:
            continue
        if it.state == "done" and it.completed_at and it.completed_at > since_at:
            out.append(word)
    return tuple(out)


def _files(touching: Sequence[D.Commit], globs: Sequence[str]) -> tuple[str, ...]:
    seen: dict[str, None] = {}
    for c in touching:
        for p in c.paths:
            if any(inside(p, g) for g in globs):
                seen.setdefault(p, None)
    return tuple(seen)


def _moved(repo: Path, globs: Sequence[str], since: str, base: str) -> tuple[tuple[str, str], ...]:
    """Files a glob NAMES (one without wildcards is a path) that were renamed or deleted."""
    literal = [g for g in globs if not any(ch in g for ch in "*?[")]
    if not literal:
        return ()
    got = D.moved_or_gone(repo, literal, since, base)
    return tuple((old, new or "deleted") for old, new in sorted((got or {}).items()))


def _fold_order(ev: Any) -> tuple[int, str, str]:
    """Where the fold applies the event among those of one instant: `Event.sort_key` itself,
    the id included; the same three fields for a row that is not an `Event`."""
    key = getattr(ev, "sort_key", None)
    if callable(key):
        return key()
    return getattr(ev, "lamport", 0), str(getattr(ev, "agent", "")), str(getattr(ev, "id", ""))


def _review_stamp(events: Iterable[Any], item: str, how: str, at: str) -> dict[str, str]:
    """The `written_at` stamp of the very write `reviewed_at` chose as the last review: the
    filing (the `.added` event of time ``at``) or the description rewrite of time ``at``. Read
    from that event and not from the folded item, whose stamp a later write that is no review
    (the same definition filed again by another clone) may have replaced. ``{}`` when that
    event carries none or is not among ``events``.

    Several such events may share the instant (merged logs, a coarse clock). The fold keeps the
    FIRST filing of one definition and the LAST rewrite, and so does this."""
    same = [
        ev
        for ev in events
        if getattr(ev, "subject", None) == item
        and getattr(ev, "ts", "") == at
        and (str(ev.kind).endswith(".added") if how == "filed" else _describes(ev))
    ]
    if not same:
        return {}
    chosen = min(same, key=_fold_order) if how == "filed" else max(same, key=_fold_order)
    return written_at_of(getattr(chosen, "data", None) or {})


def _recorded(it: Any, how: str, base: str, stamp: dict[str, str]) -> tuple[str, str]:
    """``(sha, write)``: the commit the last review recorded (``stamp``, its event's
    `written_at`) and which write that was ("filed" or "edit"); else two empty strings. A
    `fresh:` tag the item was filed with is the review, as before.

    Only a stamp taken on ``base``, the branch being measured, is used. An item stamped on one
    branch and later bound to another (a release line, a develop branch) would be measured over
    ``sha..base``, which counts what that other branch already held when the item was written:
    for it the lookup by time on ``base`` stays, as before the stamp existed."""
    sha = stamp.get("sha", "") if stamp.get("base") == base else ""
    if how not in ("filed", "edit") or not sha or (how == "filed" and stamp_of(it.tags)):
        return "", ""
    return sha, how


def measure(
    repo: Path, state: Any, events: Iterable[Any], item: str, *, cfg: Any = None
) -> Freshness | None:
    """The drift of task ``item`` against its base (the item's recorded one, else the default
    branch), or None when the item is not there. A git failure is answered in `detail` and claims no
    drift: not knowing is not drift."""
    it = state.items.get(item)
    if it is None:
        return None
    base = it.base or W.default_branch(repo)
    tip = D.stamp(repo, base)
    events = list(events)
    at, how, since = reviewed_at(it.created_at, events, item)
    recorded, event = _recorded(it, how, base, _review_stamp(events, item, how, at))
    if recorded:  # the write that is the last review recorded its commit: no lookup by time
        since, how = recorded, "recorded"
    if how == "filed" and stamp_of(it.tags):
        # a stamp no review event carries (an item filed or imported WITH the tag) is the review
        since, how, at = stamp_of(it.tags), "stamp", ""
    elif not since:
        since = D.sha_before(repo, base, at) if at else ""
    if since and not at:
        at = D.sha_time(repo, since)  # decisions and finished items are judged from the stamp's day
    if not since or not tip:
        return Freshness(
            item, base, "", how, tip, detail="the stamp or the base does not resolve", event=event
        )
    globs = [str(g) for g in it.globs]
    allc: Sequence[D.Commit] = ()
    touching: Sequence[D.Commit] = ()
    if globs:
        got = D.commits_touching(repo, since, base, globs)
        if got is None:
            return Freshness(
                item, base, since, how, tip, detail="git could not list the commits", event=event
            )
        allc, touching = got
    decisions = (
        tuple(f"{c.id} ({c.how})" for c in D.decisions_changed(state, globs, at)) if at else ()
    )
    return Freshness(
        item, base, since, how, tip, len(allc), len(touching), _files(touching, globs),
        decisions, _moved(repo, globs, since, base),
        named_finished(it.body, state, item, at) if at else (),
        event=event,
    )  # fmt: skip


def _named(items: Sequence[str]) -> str:
    """The first ``NAMED`` of ``items`` joined, and how many more there are."""
    more = f" +{len(items) - NAMED}" if len(items) > NAMED else ""
    return ", ".join(items[:NAMED]) + more


def text_of(f: Freshness, *, warn: int, block: int) -> tuple[str, str]:
    """``(level, text)``: level is "block", "warn" or "" (silent). The text names what moved and
    how to settle the task."""
    if not f.drifted:
        return "", ""
    level = ""
    if block and f.touching >= block:
        level = "block"
    elif warn and (f.touching >= warn or f.decisions or f.moved or f.finished):
        level = "warn"
    if not level:
        return "", ""
    more = f" +{len(f.files) - NAMED}" if len(f.files) > NAMED else ""
    shown = ", ".join(f.files[:NAMED]) + more
    parts = [
        f"{f.touching} commit{'s' if f.touching != 1 else ''} on {f.base} touched your files"
        + (f" ({shown})" if shown else "")
    ]
    if f.decisions:
        parts.append(f"decisions changed: {_named(f.decisions)}")
    if f.moved:
        parts.append("moved or deleted: " + _named([f"{a} -> {b}" for a, b in f.moved]))
    if f.finished:
        parts.append(f"finished since it was written: {_named(f.finished)}")
    wrote = f.event if f.how == "recorded" else f.how
    since = {"filed": "filed", "stamp": "stamped"}.get(wrote, "last reviewed")
    head = f"{f.item} has DRIFTED since it was {since}: "
    fix = (
        "settle it before relying on it: REVISED (edit its body), OBSOLETE (abandon it), or "
        f"CONFIRMED (read the new code, then `ddflow update {f.item} --add-tags fresh:{f.tip[:12]}`)"
    )
    return level, head + "; ".join(parts) + ". " + fix
