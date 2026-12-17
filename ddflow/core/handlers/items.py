"""Fold handlers: item definition and lifecycle: added, updated, removed, state changes, reopen, unblock.

`model.HANDLERS` maps each event kind to an `_h_*` function here -- directly, or through
the small wrapper or factory call it shows. Everything in this module is pure."""

from __future__ import annotations

from typing import Any

from ..complexity import valid_lines
from ..events import Event, changelog_of
from ..records import ABANDONED, BLOCKED, DONE, OPEN, RUNNING, WORK_KINDS, Item, State
from ..records.items import DESCRIPTION, WRITTEN_AT, written_at_of
from ._common import _item


def _safe_parent(st: State, item_id: str, parent: str) -> str:
    """``parent``, unless accepting it would make ``item_id`` its own ancestor.

    A self-parented item is its own open descendant, so it is permanently an umbrella:
    never offered, never claimable, never completable, and the only diagnosis is a
    blocked item that names itself. No CLI or MCP path can produce one today, but
    `fold` must survive a hand-written or future-version event — it is the one function
    in this package that is fed arbitrary JSON from disk and has no right to refuse it.
    """
    if not parent or parent == item_id:
        return ""
    seen = {item_id, parent}
    node = st.items.get(parent)
    while node is not None and node.parent:
        if node.parent == item_id:
            return ""
        if node.parent in seen:
            break
        seen.add(node.parent)
        node = st.items.get(node.parent)
    return parent


#: Marks a task that was filed PROPOSED (D-sdd-plan-modes): `plan apply` and the importers
#: of other tools' specs. It is the existing BLOCKED state with this reason, so nothing the
#: scheduler, `next` or `claim` already refuse changes; `plan confirm` is what releases it.
PROPOSED_PREFIX = "proposed by plan:"


def proposed_reason(plan_id: str) -> str:
    """The blocked reason of a task proposed by plan ``plan_id``."""
    return (
        f"{PROPOSED_PREFIX}{plan_id}: not ready until the operator confirms "
        f"(`ddflow plan confirm {plan_id} --yes --reason ...`)"
    )


def _definition(ev: Event) -> dict[str, Any]:
    return {
        "event": ev.id or ev.compute_id(),
        "agent": ev.agent,
        "lamport": ev.lamport,
        "ts": ev.ts,
        "title": ev.data.get("title", ""),
        "body": ev.data.get("body", ""),
        "data": dict(ev.data),
    }


def _h_added(st: State, ev: Event, kind: str) -> None:
    """Define an item -- or, when a live item is already defined differently, contest it.

    A re-add of a REMOVED id is a new definition and ends any old contest. The same
    definition arriving twice (identical data) is not a contest: nothing would be lost.
    """
    prior = st.definitions.get(ev.subject)
    it = _item(st, ev, kind)
    mine = _definition(ev)
    if prior is not None and not it.removed and _defined(prior) != _defined(mine):
        if not it.contested:
            it.contested = [prior]
        if all(_defined(d) != _defined(mine) for d in it.contested):
            it.contested.append(mine)
    elif it.removed:
        it.contested = []
    # The same definition filed again (another clone) is no rewrite of the description: the
    # item keeps the commit its first filing was written against. After a rewrite in between,
    # this add puts the definition's words back, and its own stamp comes with them: the words
    # and the commit they were written against stay one pair.
    again = prior is not None and not it.removed and _defined(prior) == _defined(mine)
    kept = dict(it.written_at), it.written_by, it.written_ts
    st.definitions[ev.subject] = mine
    _apply_definition(st, it, ev.data, kind)
    it.written_ts = ev.ts
    if again and kept[1] == "filed":
        it.written_at, it.written_by, it.written_ts = kept


def _defined(definition: dict[str, Any]) -> dict[str, Any]:
    """What a definition SAYS, for telling two apart: its payload without the commit it was
    written against. The same item filed on two tips (two clones) is one definition."""
    return {k: v for k, v in definition["data"].items() if k != WRITTEN_AT}


def _apply_definition(st: State, it: Item, d: dict[str, Any], kind: str) -> None:
    it.kind = kind
    # The stamp of THIS write, or none: an add that recorded no commit (an older ddflow) must
    # not leave the item measured from the commit of a definition it replaced.
    it.written_at = written_at_of(d)
    it.written_by = "filed"
    it.title = d.get("title", it.title)
    it.parent = _safe_parent(st, it.id, d.get("parent", it.parent))
    it.needs = list(d.get("needs", it.needs))
    it.globs = list(d.get("globs", it.globs))
    it.resources = list(d.get("resources", it.resources))
    it.body = d.get("body", it.body)
    estimate = d.get("estimate_lines")
    it.estimate_lines = estimate if valid_lines(estimate) else None
    it.needs_apply = d.get("needs_apply", it.needs_apply)
    it.inherit = bool(d.get("inherit", it.inherit))
    it.tags = list(d.get("tags", it.tags))
    it.priority = int(d.get("priority", it.priority))
    it.source = d.get("source", it.source)
    it.fixes = list(d.get("fixes", it.fixes))
    it.followup_of = d.get("followup_of", it.followup_of)
    it.followup_gate = d.get("followup_gate", it.followup_gate)
    for f in ("line", "port_of", "port_from", "port_strategy", "promote_from", "promote_to"):
        setattr(it, f, d.get(f, getattr(it, f)))
    it.removed = False
    _reopen_done_parent(st, it.id)
    plan_id = d.get("proposed")
    again = it.state == BLOCKED and (it.blocked_reason or "").startswith(PROPOSED_PREFIX)
    if plan_id and kind == "task" and (it.state == OPEN or again):
        it.state = BLOCKED
        it.blocked_reason = proposed_reason(str(plan_id))


def _reopen_done_parent(st: State, child_id: str) -> None:
    """Re-open a phase that just gained an open task (bug B86e99de0c6): a phase that
    reports done must hold no open task, so a task filed -- or re-opened -- under a DONE
    phase invalidates the phase's completion, however it closed (normal or imported). Its
    gates and `completed_at` clear, so the phase pipeline re-runs. A NEW task under a
    truly-closed (imported) phase is refused by ``services.items.closed_phase_parent``
    before any event is written; the fold reaches an imported phase only when one of its
    tasks re-opens, which also re-opens the phase rather than leaving it done.
    """
    child = st.items.get(child_id)
    if child is None or child.kind == "phase" or not child.parent:
        return
    if child.terminal:
        # Only OPEN work re-opens a done phase. A re-add of a task that is still DONE (or
        # abandoned) under a done phase must not invalidate it: the phase still holds no
        # open task. `item.reopened` sets the child OPEN before this runs.
        return
    parent = st.items.get(child.parent)
    if parent is None or parent.kind != "phase" or parent.state != DONE:
        return
    parent.state = OPEN
    parent.completed_at = ""
    parent.gates = {}
    parent.lease = None
    st.imported_done.discard(parent.id)


def _h_updated(st: State, ev: Event, kind: str) -> None:
    it = _item(st, ev, kind)
    d = ev.data
    for f in ("title", "parent", "body", "blocked_reason", "line", "author_model"):
        if f in d:
            setattr(it, f, _safe_parent(st, it.id, d[f]) if f == "parent" else d[f])
    # ``sha`` is correction-only: complete uses the event field as the landing record,
    # whereas generic item updates continue not to expose it.
    if "sha" in d:
        it.merged_sha = str(d["sha"])
    for f in ("needs", "globs", "tags", "resources", "landed_paths", "fixes"):
        if f in d:
            setattr(it, f, list(d[f]))
    if "needs_apply" in d:
        it.needs_apply = str(d["needs_apply"])
    if "inherit" in d:
        it.inherit = bool(d["inherit"])
    if "globs" in d:
        it.globs_declared = True
    _restamp(it, d, ev.ts)
    if d.get("kind") in WORK_KINDS and it.kind != "phase":
        it.kind = d["kind"]
    if "priority" in d:
        it.priority = int(d["priority"])
    for f in ("landed_before", "landed_after"):
        if d.get(f):
            setattr(it, f, str(d[f]))


def _restamp(it: Item, d: dict[str, Any], ts: str) -> None:
    """A description edit carries the commit it was written against; one that carries none (an
    older ddflow, a route that does not stamp) ends the earlier stamp: that commit is no longer
    what the description was written against (INT-written-at). Any other edit leaves it."""
    if any(f in d for f in (*DESCRIPTION, WRITTEN_AT)):
        it.written_at = written_at_of(d)
        it.written_by, it.written_ts = "edit", ts


def _h_need_lifted(st: State, ev: Event) -> None:
    """`phase.need_lifted`: one edge of an item's `needs` removed with a reason, or (undo)
    put back. The reason stays on the item so the doctor can list what is lifted."""
    it = st.items.get(ev.subject)
    need = str(ev.data.get("need", ""))
    if it is None or not need:
        return
    if ev.data.get("undo"):
        it.lifted_needs.pop(need, None)
        if need not in it.needs:
            it.needs.append(need)
    else:
        it.needs = [n for n in it.needs if n != need]
        it.lifted_needs[need] = str(ev.data.get("reason", ""))


def _h_removed(st: State, ev: Event, kind: str) -> None:
    _item(st, ev, kind).removed = True


def _h_state(new_state: str):
    def handler(st: State, ev: Event) -> None:
        it = _item(st, ev, ev.data.get("kind", "task"))
        it.state = new_state
        if new_state == RUNNING:
            it.blocked_reason = ""
            if it.lease is not None:
                it.lease.started = True
        elif new_state == BLOCKED:
            it.blocked_reason = ev.data.get("reason", "")
        elif new_state == DONE:
            it.completed_at = ev.ts
            if ev.data.get("imported"):
                st.imported_done.add(ev.subject)
            else:
                st.imported_done.discard(ev.subject)
            # `or`, not a default: `complete` without --sha writes "sha": "", which used
            # to ERASE the sha `merge` recorded -- so no finished item was ever found on
            # any branch, and every version's item list and item-based bump were empty.
            it.merged_sha = ev.data.get("sha") or it.merged_sha
            # The importer has always written this -- `{"imported": True, "evidence":
            # "ticked in docs/todo.md:41"}` -- and the fold has always thrown it away,
            # so the one record of WHY an item was closed without running a single gate
            # existed only in the raw log. Third instance of this class in this series.
            it.completion_evidence = ev.data.get("evidence", it.completion_evidence)
            it.changelog = changelog_of(ev.data.get("changelog")) or it.changelog
            it.author_model = (
                ev.data.get("author_model") or ev.data.get("author_family") or it.author_model
            )
        elif new_state == ABANDONED:
            it.blocked_reason = ev.data.get("reason", "")

    return handler


def _h_reopened(st: State, ev: Event) -> None:
    """A DONE item returns to OPEN because its completion did not hold (`ddflow verify
    --reopen`), or an ABANDONED one because the abandon is undone (`ddflow roadmap review
    rollback` of an exact duplicate). Anything else is left exactly as it is."""
    it = st.items.get(ev.subject)
    if it is None or not it.terminal:
        return
    it.state = OPEN
    it.completed_at = ""
    st.imported_done.discard(ev.subject)
    it.lease = None
    it.gates = {}
    it.paused = {}
    it.reopened.append(
        {
            "at": ev.ts,
            "by": ev.agent,
            "reason": ev.data.get("reason", ""),
            "claims": list(ev.data.get("claims") or []),
            "forced": bool(ev.data.get("forced")),
        }
    )
    _reopen_done_parent(st, ev.subject)


def _h_item_reworked(st: State, ev: Event) -> None:
    """A re-claim of an item that had already merged reopens that stale merge: the landing
    is no longer `merged_sha`, so it clears, and the item's gates clear with it -- a rework
    re-gates the new work in the normal order, exactly like `item.reopened`
    (B-rework-of-merged-item-keeps-stale-merge). The prior landing is kept on
    `reopened_merge`, so the gates that need it can accept the already-landed work
    (B600455cc2a)."""
    it = st.items.get(ev.subject)
    if it is None:
        return
    it.reopened_merge = ev.data.get("sha") or ""
    it.merged_sha = ""
    it.paused = {}
    it.merged_head = ""
    it.landed_before = ""
    it.landed_after = ""
    it.gates = {}


def _h_unblocked(st: State, ev: Event) -> None:
    """Release a BLOCKED item back to OPEN. Anything else is left exactly as it is.

    Without this there was no way back: a blocked item could only be forced past with
    `claim --force`, which also overrides dependencies and live leases. An import that
    lands a project's deferred work as BLOCKED needs the one-word inverse, or "held" is
    a synonym for "lost".
    """
    it = st.items.get(ev.subject)
    if it is None or it.state != BLOCKED:
        return
    it.state = OPEN
    it.blocked_reason = ""
