"""Many item edits as ONE decision: `batch` and `fold` (DX-task-fold).

Every edit is planned against the same state before anything is recorded (`items.plan_edit`,
the function `update` records), the dependency graph is checked for a cycle the batch would
CREATE, and then the events go in under one lock. A refusal anywhere records nothing; a dry
run shows the diff and records nothing either. `fold` is a batch whose last step abandons the
duplicate -- the engine is this one function, for every surface.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ..config import csv_list
from ..core import outcome as O
from ..core.graph import find_cycles
from ..core.stuck import gone
from ..services import leases as L
from ..services.intent import written_at as WA
from ..services.lanes.chain_writes import append_prepared_terminals, prepare_terminal_ledger
from ..services.logview import log_view
from ._base import _load, _load_fresh, events_of
from .items import ItemEdit, plan_edit

#: ItemEdit fields a batch entry may not set: they act on the checkout, not on the plan --
#: or, `parent`/`kind`, are checked against the queue as it stands, which a batch changes.
_NOT_BATCHABLE = ("worktree", "queue", "landed", "parent", "kind")
_LISTS = (
    "needs",
    "add_needs",
    "remove_needs",
    "tags",
    "add_tags",
    "remove_tags",
    "resources",
)


def _edit_of(entry: dict[str, Any]) -> ItemEdit | str:
    """An `ItemEdit` from one batch entry, or why it is not one."""
    known = {f.name for f in dataclasses.fields(ItemEdit)} - set(_NOT_BATCHABLE)
    bad = sorted(set(entry) - known - {"id"})
    if bad:
        return f"unknown or unbatchable field(s) {bad}; allowed: {sorted(known)}"
    values = {
        k: (csv_list(v) if k in _LISTS and isinstance(v, str) else v) for k, v in entry.items()
    }
    values.pop("id")
    return ItemEdit(**values)


def _cycles(needs: dict[str, list[str]]) -> set[tuple[str, ...]]:
    return {tuple(c) for c in find_cycles(needs, edges=lambda n: n)}


def _plan(cfg, st, entries, abandon, kind):
    """``(plans, unchanged)`` -- each plan ``(item, fields)`` -- or the Outcome that stops the batch."""
    seen: set[str] = set()
    plans: list[tuple[Any, dict[str, Any]]] = []
    unchanged: list[str] = []
    for n, entry in enumerate(entries, 1):
        iid = entry.get("id") if isinstance(entry, dict) else None
        if not iid:
            return O.failed(kind, f"entry {n} has no 'id'")
        if iid in seen:
            return O.failed(kind, f"{iid} appears twice: merge its edits into one entry", id=iid)
        seen.add(iid)
        it = st.items.get(iid)
        if it is None or it.removed:
            return O.failed(kind, f"entry {n}: no such item {iid!r}", id=iid)
        if it.terminal:
            return O.refused(kind, f"{iid} is already {it.state}; a batch edits live items", id=iid)
        edit = _edit_of(entry)
        if isinstance(edit, str):
            return O.failed(kind, f"entry {n} ({iid}): {edit}", id=iid)
        fields = plan_edit(cfg, st, it, edit)
        if isinstance(fields, O.Outcome):
            if fields.exit != O.NOTHING:
                return O.Outcome(
                    kind=kind, data={"id": iid}, exit=fields.exit, reason=fields.reason
                )
            unchanged.append(iid)
            continue
        plans.append((it, fields))
    for iid in abandon:
        gone = st.items.get(iid)
        if gone is None or gone.removed:
            return O.failed(kind, f"cannot abandon {iid!r}: no such item", id=iid)
        if gone.terminal:
            return O.refused(kind, f"{iid} is already {gone.state}; nothing to abandon", id=iid)
        if gone.lease or gone.worktree or gone.branch or gone.pr:
            return O.refused(
                kind,
                f"{iid} is claimed or has a branch or request; `ddflow abandon {iid}` disposes "
                f"of those, a batch does not",
                id=iid,
            )
    return plans, unchanged


def _cyclic_nodes(needs: dict[str, list[str]]) -> set[str]:
    """Every node on at least one cycle -- a node that can reach itself."""
    return {n for c in _cycles(needs) for n in c}


def _cycle_refusal(st, plans, abandon, kind) -> O.Outcome | None:
    """The refusal when the planned needs would create a dependency cycle that is not there now.

    Compared PER NODE, not by the reported cycle tuples: `find_cycles` rotates each cycle to
    its smallest id and re-names every item on a cycle none of its back edges passed through,
    so an unrelated edge in an ALREADY cyclic graph can change which tuples it reports and
    refuse a batch that creates none. A batch creates a cycle only when some node that could
    not reach itself before can after (roborev).
    """
    needs = {i: list(x.needs) for i, x in st.live_by_id().items()}
    before = _cyclic_nodes(needs)
    for it, fields in plans:
        if "needs" in fields and it.id in needs:
            needs[it.id] = list(fields["needs"])
    # An abandoned item stays in the live graph (the scheduler's cycle check sees it), so it
    # stays a node here with its edges (roborev).
    after = _cycles(needs)
    created = sorted(_cyclic_nodes(needs) - before)
    if not created:
        return None
    new = [c for c in after if any(n in created for n in c)]
    shown = "; ".join(" -> ".join(c) for c in new[:3])
    return O.refused(
        kind,
        f"the batch would create a dependency cycle: {shown}",
        cycles=[list(c) for c in new],
    )


def _retargets(log, cfg, plans, kind):
    """``(retargets, None)`` for the lease changes the plans make, or ``(None, refusal)``."""
    retargets = []
    for it, fields in plans:
        globs, res = fields.get("globs"), fields.get("resources")
        if globs is None and res is None:
            continue
        lease, refusal, _accepted = L.plan_retarget(log, cfg, it.id, globs, res)
        if refusal:
            # `plan_retarget` ends by saying the wait was recorded; a batch records nothing.
            refusal = refusal.split(" The globs were not changed")[0].rstrip()
            return None, O.refused(kind, f"{refusal} Nothing in the batch was recorded.", id=it.id)
        if lease is not None and retargets:
            # Each retarget is checked against the leases as they are NOW; a second one in
            # the same batch would not see the first's new globs (roborev).
            return None, O.refused(
                kind,
                f"{it.id}: the batch retargets more than one lease ({retargets[0][0].id} "
                f"already); change one claimed item's globs or resources per batch",
                id=it.id,
            )
        if lease is not None:
            retargets.append((it, lease, globs, res))
    return retargets, None


#: Entry keys that rewrite an item's description (`ItemEdit`'s body and globs fields).
_DESCRIBES = ("body", "append_body", "globs", "add_globs", "remove_globs")


def _written_for(repo: Path, st, entries: Any) -> dict[str, dict[str, str]]:
    """Item base -> the commit an AUTHORED batch's description edits of the items on that base
    are written against (`services.intent.written_at`): git, asked before the events lock, once
    per base, and only for entries that edit a body or globs ("" is the default branch, the
    base of an item nothing has bound yet). Entries derived from the state (a roadmap-review
    apply or its rollback, a wave restamp) are not written against today's tip -- a rollback
    restores an older text -- so they record none, and freshness keeps its lookup by time."""
    out: dict[str, dict[str, str]] = {}
    if not isinstance(entries, list):
        return out
    for entry in entries:
        if not (isinstance(entry, dict) and any(k in entry for k in _DESCRIBES)):
            continue
        it = st.items.get(entry.get("id"))
        if it is not None and it.base not in out:
            out[it.base] = WA.stamp(repo, it.base)
    return {base: at for base, at in out.items() if at}


def _stamp_of(written: dict[str, dict[str, str]] | None, it) -> dict[str, str]:
    """The stamp asked for the base ``it`` has NOW, or none: an item whose base moved between
    the question and the lock is not stamped with another branch's tip."""
    return (written or {}).get(it.base) or {}


def _record(  # noqa: PLR0913 -- one decision's events, and what its edits were written against
    log,
    st,
    plans,
    abandon,
    kind,
    result,
    retargets,
    alongside=(),
    first=False,
    *,
    ledger=None,
    written: dict[str, dict[str, str]] | None = None,
) -> O.Outcome:
    """Append the planned events (the caller holds the lock and planned ``retargets``), then the
    ``alongside`` events -- ``(event kind, subject, data)`` -- a caller wants in the SAME decision
    (``first``: before the item events, so a log torn between the two holds the audit of a change
    that was not made, which a rollback refuses, never a change with no audit)."""
    if first:
        for ev_kind, subject, data in alongside:
            event = log.append(ev_kind, subject, data)
            if ledger is not None:
                ledger.observe(event)
        alongside = ()
    for it, fields in plans:
        log.append(f"{it.family}.updated", it.id, WA.stamped(fields, _stamp_of(written, it)))
    for it, lease, globs, res in retargets:
        L.retarget(log, it.id, lease, globs, res)
    append_prepared_terminals(
        log,
        (
            ("item.abandoned", iid, {"reason": why, "kind": st.items[iid].kind})
            for iid, why in abandon.items()
        ),
        ledger,
    )
    for ev_kind, subject, data in alongside:
        log.append(ev_kind, subject, data)
    return O.ok(kind, **result)


def _stranded_after(st, plans, abandon) -> tuple[list[str], list[str]]:
    """``(stranded, drop_edges)`` the abandon leaves behind, the two facts
    `lifecycle.abandon` records and a plain `apply(abandon=)` did not: the live dependents
    whose needs -- AFTER the batch's own needs edits -- still name an abandoned id, and the
    command that drops each such edge."""
    if not abandon:
        return [], []
    needs = {
        iid: list(it.needs) for iid, it in st.items.items() if not it.removed and not it.terminal
    }
    for it, fields in plans:
        if "needs" in fields:
            needs[it.id] = list(fields["needs"])
    stranded: list[str] = []
    drop_edges: list[str] = []
    for dep, deps in needs.items():
        if dep in abandon:
            continue
        lost = [aid for aid in sorted(abandon) if aid in deps]
        if not lost:
            continue
        stranded.append(dep)
        # One command per stranded dependent that drops every edge to an abandoned id
        # (and to any already-removed dependency), so each is listed once with the fix.
        keep = [n for n in deps if n not in abandon and not (n in st.items and gone(st.items[n]))]
        rest = ",".join(keep)
        drop_edges.append(f'ddflow update {dep} --needs "{rest}"')
    return stranded, drop_edges


def apply(
    repo: Path,
    entries: list[dict[str, Any]] | Callable[[Any], list[dict[str, Any]]],
    *,
    abandon: dict[str, str] | None = None,
    dry_run: bool = False,
    agent: str = "",
    kind: str = "item.batch",
    alongside: Callable[[Any, dict[str, Any]], list[tuple[str, str, dict[str, Any]]]] | None = None,
    alongside_first: bool = False,
) -> O.Outcome:
    """Apply ``entries`` (``{"id": ..., <ItemEdit field>: ...}``) and abandon the items in
    ``abandon`` (id -> reason), all or nothing. ``dry_run`` plans and records nothing.

    ``alongside(state, result)`` (the state the batch is planned against, under the lock when it
    records; the result the batch reports) returns more events to append in the same decision
    -- an audit record, a reopen -- and may raise to stop the batch before anything is written;
    a dry run calls it too (and appends nothing), so it refuses what the real run would."""
    abandon = abandon or {}
    if dry_run:
        return _decide(
            *_load(repo, agent),
            entries,
            abandon,
            kind,
            dry_run=True,
            alongside=alongside,
            first=alongside_first,
        )
    log, _cfg, st = _load(repo, agent)
    written = _written_for(repo, st, entries)

    # Planned AGAIN under the lock, from the state read there: two batches racing would
    # otherwise each pass the cycle check against the same snapshot and both commit.
    # The fold is made outside the lock and the log proved unchanged under it
    # (`decide_then_append`), so a racing batch still re-plans from the state it lands on.
    def read_decision():
        loaded = _load_fresh(repo, agent)
        current_log, cfg, st = loaded
        ledger = prepare_terminal_ledger(
            current_log, enabled=bool(abandon) and cfg.lanes.chain_ledger, events=events_of(st)
        )
        return loaded, ledger

    with log_view(), log.decide_then_append(read_decision) as (loaded, ledger):
        return _decide(
            *loaded,
            entries,
            abandon,
            kind,
            dry_run=False,
            alongside=alongside,
            first=alongside_first,
            ledger=ledger,
            written=written,
        )


def _decide(  # noqa: PLR0913 -- the loaded log, the batch and how it is recorded
    log,
    cfg,
    st,
    entries,
    abandon,
    kind,
    *,
    dry_run: bool,
    alongside=None,
    first: bool = False,
    ledger=None,
    written: dict[str, dict[str, str]] | None = None,
) -> O.Outcome:
    """Plan the batch from ``st``, check it, and record it unless ``dry_run``."""
    if callable(entries):
        entries = entries(st)  # derived from THIS state, so under the lock from the locked one
    planned = _plan(cfg, st, entries, abandon, kind)
    if isinstance(planned, O.Outcome):
        return planned
    plans, unchanged = planned
    refusal = _cycle_refusal(st, plans, abandon, kind)
    if refusal is not None:
        return refusal
    if not plans and not abandon and alongside is None:
        return O.nothing(kind, "nothing to change: no entry changes anything", unchanged=unchanged)
    result = {
        "dry_run": dry_run,
        "edits": [
            {
                "id": it.id,
                "changed": sorted(f),
                "fields": f,
                "before": {k: getattr(it, k, None) for k in f},
            }
            for it, f in plans
        ],
        "unchanged": unchanged,
        "abandoned": sorted(abandon),
    }
    result["stranded"], result["drop_edges"] = _stranded_after(st, plans, abandon)
    # The lease check runs on a dry run too: it must not promise what the real run refuses.
    retargets, refusal = _retargets(log, cfg, plans, kind)
    if refusal is not None:
        return refusal
    more = (
        alongside(st, result) if alongside is not None else []
    )  # a dry run must not promise what the real run refuses
    if dry_run:
        return O.ok(kind, **result)
    return _record(
        log,
        st,
        plans,
        abandon,
        kind,
        result,
        retargets,
        more,
        first,
        ledger=ledger,
        written=written,
    )


def _fold_entries(st, a, b, why: str) -> tuple[dict[str, dict[str, Any]], list[str]]:
    """The batch entries that fold ``a`` into ``b``, and the dependents it re-points."""
    dup, keep = a.id, b.id
    note = f"Folded {dup} ({a.title}): {why}." + (f"\n\n{a.body}" if a.body else "")
    entries: dict[str, dict[str, Any]] = {keep: {"id": keep, "append_body": note}}
    if a.globs:
        entries[keep]["add_globs"] = list(a.globs)
    repointed: list[str] = []
    for it in st.live_items():
        if it.id == dup or it.terminal or dup not in it.needs:
            continue
        moved = [n for n in dict.fromkeys(keep if n == dup else n for n in it.needs) if n != it.id]
        entries.setdefault(it.id, {"id": it.id})["needs"] = moved
        repointed.append(it.id)
    return entries, repointed


def fold(
    repo: Path, dup: str, keep: str, *, reason: str = "", dry_run: bool = False, agent: str = ""
) -> O.Outcome:
    """Fold the duplicate ``dup`` into the survivor ``keep`` in one transaction: ``dup``'s
    body is appended to ``keep``'s, its globs are unioned in, every live item that needs
    ``dup`` is re-pointed to need ``keep``, and ``dup`` is abandoned."""
    kind = "task.fold"
    _log, _cfg, st = _load(repo, agent)
    if dup == keep:
        return O.failed(kind, "a task cannot be folded into itself", id=dup)
    a, b = st.items.get(dup), st.items.get(keep)
    for iid, it in ((dup, a), (keep, b)):
        if it is None or it.removed:
            return O.failed(kind, f"no such item {iid!r}", id=iid)
    if a.terminal or b.terminal:
        done = dup if a.terminal else keep
        return O.refused(
            kind, f"{done} is already {st.items[done].state}; fold live tasks", id=done
        )
    if a.lease or a.worktree:
        return O.refused(
            kind,
            f"{dup} is claimed; release it (`ddflow release {dup}`) before folding it away",
            id=dup,
        )
    why = reason or f"duplicate of {keep}"
    repointed: list[str] = []

    def derive(state) -> list[dict[str, Any]]:
        # Re-derived from the state the batch is planned against (under the lock when it
        # records), so a dependent's needs changed meanwhile are not overwritten (roborev).
        entries, moved = _fold_entries(state, state.items[dup], state.items[keep], why)
        repointed[:] = moved
        return list(entries.values())

    out = apply(
        repo,
        derive,
        abandon={dup: f"folded into {keep}: {why}"},
        dry_run=dry_run,
        agent=agent,
        kind=kind,
    )
    if out.data is not None and out.exit == O.OK:
        out.data.update(dup=dup, keep=keep, repointed=sorted(repointed))
    return out
