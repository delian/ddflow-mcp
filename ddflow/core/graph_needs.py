"""Who a phase's `needs` bind (D-phase-needs-scope-accepted-2026-11-11).

One place decides whether an ancestor's `needs` reach a descendant, so readiness, waves,
loops and the doctor agree. A phase's `needs_apply` is:

* ``"phase"`` (the default for a new phase) -- the needs bind the phase itself only; its tasks
  do not inherit them unless a task opts in with ``inherit``;
* ``"tasks"`` -- the tasks inherit too;
* ``""`` -- a phase written before the flag: the historical behaviour (its tasks inherit)
  until it is migrated (`ddflow phase update <id> --needs-apply phase|tasks`).

A task parent (an umbrella) always passes its needs down, as before.
"""

from __future__ import annotations

from .records import Item, State

NEEDS_APPLY = ("phase", "tasks")


def binds_descendant(anc: Item, it: Item) -> bool:
    """Do ``anc``'s needs bind ``it``, a descendant of it?"""
    if anc.kind != "phase":
        return True
    return anc.needs_apply != "phase" or it.inherit


def legacy_inheriting_phases(st: State) -> list[Item]:
    """Live phases whose tasks inherit the phase's needs only because no scope was ever
    chosen: the ones whose behaviour a migration to "phase" would change."""
    return [
        p
        for p in st.items.values()
        if p.kind == "phase"
        and not p.removed
        and not p.terminal
        and not p.needs_apply
        and p.needs
        and any(not st.items[t].inherit for t in st.descendants(p.id))
    ]


def active_lifts(st: State) -> list[tuple[str, str, str]]:
    """``(item, need, reason)`` for every edge removed by `phase lift` and not undone."""
    return [
        (i.id, need, why)
        for i in st.items.values()
        if not i.removed
        for need, why in sorted(i.lifted_needs.items())
    ]


def locked(floors: list[str], item: str, need: str) -> bool:
    """Is the edge ``item -> need`` a floor? Entries are ``item:need``, ``*:need`` or ``need``."""
    return any(f in (f"{item}:{need}", f"*:{need}", need) for f in floors)


def doctor_notes(st: State) -> list[str]:
    """Notes for the doctor: lifted edges, and phases whose behaviour a migration changes."""
    notes = [
        f"phase need lifted: {i} no longer waits on {n} ({why})" for i, n, why in active_lifts(st)
    ]
    for p in legacy_inheriting_phases(st):
        notes.append(
            f"{p.id}: its tasks inherit the phase's needs (written before needs_apply); "
            f"`ddflow phase update {p.id} --needs-apply phase` would stop that, "
            f"`--needs-apply tasks` keeps it explicit"
        )
    return notes
