"""The phase dependencies as a DAG: edges, mutual pairs, cycles, the implied order.

A phase's ``needs`` is the operator-authored dependency graph over the phases
(``phase add --needs``). The phase-level edges order phases — a phase that needs
another closes only after it — and its tasks inherit them (``docs_ignore_phase_needs``
excuses docs-only tasks). A cycle among phases is a *mutual* phase dependency: two (or
more) phases that each wait on another, which can never order anything it binds. The
falsifier for resolving those is this package's ``phase_cycles`` returning a cycle.

Pure over the folded ``State``: it re-derives the DAG from ``needs`` (r-derive-dont-store),
ignores edges to non-phase ids (a phase that needs a task or a finished phase holds
nothing back at *this* level), and reports cycles through ``core.graph.find_cycles`` —
the same walk the loop detector's ``_static_cycles`` uses — rather than a second reader.
"""

from __future__ import annotations

from ..graph import find_cycles
from ..model import State


def phase_edges(state: State) -> dict[str, list[str]]:
    """``phase id -> the live phases it needs``, needs to non-phase ids left out.

    The DAG's nodes are the live (non-removed) phases; only ``needs`` that point at
    another live phase are edges here. A need on a task id (a stray ``B-gap-*``) or on
    a removed phase sequences nothing at the phase level, so it is not an edge.
    """
    phases = {p.id for p in state.phases()}
    return {
        pid: sorted(n for n in it.needs if n in phases)
        for pid, it in state.items.items()
        if it.kind == "phase" and not it.removed
    }


def phase_cycles(state: State) -> list[list[str]]:
    """Every dependency cycle among the live phases, each reported once as a list.

    The falsifier of resolving mutual phase dependencies: a non-empty result means at
    least one phase waits on itself through a ring of phases, and that ring cannot
    order anything until one ``needs`` edge is removed (``ddflow update <id> --needs``).
    """
    phases = {p.id: p for p in state.phases()}
    return find_cycles(phases, edges=lambda it: list(it.needs))


def mutual_phase_pairs(state: State) -> list[tuple[str, str]]:
    """The two phase pairs that ``needs`` each other directly: ``(a, b)`` with
    ``a needs b`` and ``b needs a``, ``a < b``, sorted. A longer ring is a cycle but not
    a pair; ``phase_cycles`` is the complete check."""
    edges = phase_edges(state)
    return sorted((a, b) for a, bs in edges.items() for b in bs if a in edges.get(b, ()) and a < b)


def phase_layers(state: State) -> list[list[str]]:
    """The phases in the order the DAG implies, one layer per rank.

    A layer holds the phases whose remaining ``needs`` are all satisfied by earlier
    layers (or which need nothing): what can proceed now. When the graph is acyclic
    every layer is concurrently executable against the ones before it (the ready
    phase reads ``needs``, not ``layers``, so this is a report, not the scheduler).

    A cycle has no such order, and neither does any phase downstream of one (it waits
    on a member that can never finish). When nothing is left that can proceed — which
    only happens when ``phase_cycles`` is non-empty — every remaining phase is either on
    a cycle or downstream of one, so they are placed as one final layer rather than
    raising. That is the same decision ``services.export.roadmap_calc.order`` makes.
    Deterministic: phases are ``id``-sorted within a layer and layer membership is
    stable across runs.
    """
    edges = phase_edges(state)
    left = sorted(edges)
    unmet = {pid: set(needs) for pid, needs in edges.items()}
    layers: list[list[str]] = []
    while left:
        ready = [pid for pid in left if not unmet[pid]]
        if not ready:  # a cycle leaves nothing that can proceed: place the rest as one layer
            layers.append(left)
            break
        for pid in ready:
            for other in left:
                unmet[other].discard(pid)
        layers.append(ready)
        left = [pid for pid in left if pid not in ready]
    return layers
