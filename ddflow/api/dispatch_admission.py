"""Capacity, conflict and foreign-recovery admission for dispatch actions."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

from ..config import Config
from ..core.admission import glob_clashes
from ..core.graph import closure
from ..core.schedule import needs_tree
from ..services import leases as L
from ..services import orchestrator as ORCH
from ..services import recovery_trigger as RTR
from ..services.dispatch import actions as ACT
from ..services.dispatch.actions_common import _resume_ask
from ..services.lanes import owner as OW
from ..services.lanes import owner_scope as OS
from .lifecycle.reservations import _resource_blocker


def _scope_ids(st, phase: str, phase_only: bool) -> set[str] | None:
    """Item ids in the phase and, unless hidden, its upstream dependency closure."""
    if not phase:
        return None
    scope = st.descendants(phase) | {phase}
    if phase_only:
        return scope
    with_deps = set(scope)
    for iid in scope:
        with_deps.update(closure(iid, lambda n: st.items[n].needs if n in st.items else ()))
    return with_deps


def _at_capacity(capacity, item, verb: str, reserved: frozenset[str]) -> bool:
    if capacity is None or verb not in {"recover", "resume", "fill"}:
        return False
    eligible = item is not None and item.id in reserved
    flight = (
        capacity.flight
        if eligible
        else (capacity.flight if capacity.ordinary_flight is None else capacity.ordinary_flight)
    )
    trees = (
        capacity.tree
        if eligible
        else (capacity.tree if capacity.ordinary_tree is None else capacity.ordinary_tree)
    )
    return flight <= 0 or ((item is None or needs_tree(item)) and trees <= 0)


def _at_conflict(state, cfg, item, controller: str, live: dict, offered: list, verb: str) -> bool:
    if item is None or verb not in {"recover", "resume", "fill"}:
        return False
    occupied = dict(live)
    for accepted in offered:
        if accepted is not None:
            occupied[accepted.id] = SimpleNamespace(resources=accepted.resources)
    if _resource_blocker(cfg, item, occupied) is not None:
        return True
    return bool(
        glob_clashes(state, cfg, item, item.globs, holder=controller, against="live", live=live)
        or glob_clashes(
            state,
            cfg,
            item,
            item.globs,
            against="offered",
            others=[accepted for accepted in offered if accepted is not None],
        )
    )


def _consume_capacity(capacity, row: dict, item, reserved: frozenset[str]):
    work = row["verb"] in {"recover", "resume", "fill"}
    if capacity is None or row["state"] != "actionable" or not work:
        return capacity
    wants_tree = item is None or needs_tree(item)
    ordinary = item is None or item.id not in reserved
    ordinary_flight = capacity.ordinary_flight
    ordinary_tree = capacity.ordinary_tree
    remaining_flight = max(0, capacity.flight - 1)
    remaining_tree = capacity.tree - 1 if wants_tree else capacity.tree
    of = capacity.flight if ordinary_flight is None else ordinary_flight
    ot = capacity.tree if ordinary_tree is None else ordinary_tree
    if ordinary:
        of = max(0, of - 1)
        if wants_tree:
            ot = max(0, ot - 1)
    return replace(
        capacity,
        flight=remaining_flight,
        tree=remaining_tree,
        ordinary_flight=min(remaining_flight, of),
        ordinary_tree=min(remaining_tree, ot),
    )


def _admission_enabled(cfg: Config, verb: str, *, ignore_auto_resume: bool = False) -> bool:
    """Apply the global switch to new work, keeping completion's own configured mode."""
    new_work = verb in {"recover", "resume", "fill"}
    return (
        (not new_work or bool(getattr(cfg.dispatch, "enabled", True)))
        and not ACT._disabled(cfg, verb)
        and not (verb == "resume" and cfg.lanes.auto_resume == "off" and not ignore_auto_resume)
    )


def _admit_rows(
    cfg: Config,
    monitored: list[ORCH.Act],
    owner: str,
    now: float,
    remaining: dict[str, int] | None = None,
    repo: Path | None = None,
    recovery_blocks: dict[str, str] | None = None,
    capacity=None,
    state=None,
) -> list[dict]:
    """Render rows while applying scheduler capacity and glob admission in walk order."""
    slots, reserved, live = capacity or (None, frozenset(), {})
    offered = []
    rows = []
    for a in monitored:
        enabled = _admission_enabled(cfg, a.verb)
        item = state.items.get(a.item) if state is not None else None
        row = ORCH.action_row(
            cfg,
            a,
            owner=owner,
            now=now,
            remaining=(remaining or {}).get(a.item),
            repo=str(repo) if repo is not None else None,
            recovery_block=(recovery_blocks or {}).get(a.item, ""),
            # lanes.auto_resume=off only makes the resume a question: its own claim
            # route stays the operator's explicit call, not a dispatch re-derivation.
            capacity_blocked=not _admission_enabled(cfg, a.verb, ignore_auto_resume=True)
            or _at_capacity(slots, item, a.verb, reserved)
            or _at_conflict(state, cfg, item, owner, live, offered, a.verb),
        )
        if enabled:
            slots = _consume_capacity(slots, row, item, reserved)
            if row["state"] == "actionable" and row["verb"] in {"recover", "resume", "fill"}:
                if item is not None:
                    offered.append(item)
        else:
            row = (
                _resume_ask(row, cfg.dispatch.next_check_s)
                if a.verb == "resume" and not ACT._disabled(cfg, "resume")
                else {**row, "mode": "off"}
            )
        rows.append(row)
    return rows


def _foreign_recovery_blocks(log, cfg, repo, st, monitored, controller, now) -> dict[str, str]:
    """Measured reasons a foreign interrupted lease cannot use autonomous adoption."""
    foreign = {
        a.item for a in monitored if a.verb == "recover" and a.holder and a.holder != controller
    }
    if not foreign:
        return {}
    blocks = {}
    for rec in L.scan(log, cfg, repo, state=st, now=now, view=True):
        if rec.kind != "expired_lease" or rec.item not in foreign or rec.holder == controller:
            continue
        if getattr(rec, "adopted", False):
            blocks[rec.item] = (
                "The harness-owned worktree requires an explicit owner decision before "
                "re-leasing it (rec.adopted=true). No automatic retry is running."
            )
            continue
        if rec.salvageable is None:
            blocks[rec.item] = (
                "Recovery could not measure the worktree; inspect and salvage it before "
                "requesting approval. No automatic retry is running."
            )
        elif rec.dirty_files:
            blocks[rec.item] = (
                f"Recovery cannot adopt {rec.dirty_files} uncommitted file(s); inspect and "
                "salvage them before requesting approval. No automatic retry is running."
            )
        # A lapsed lease proves no death: the same owner check as the automatic pass.
        elif why := _owner_refusal(log, cfg, st, rec):
            blocks[rec.item] = (
                f"Recovery will not take {rec.holder}'s claim over by itself: {why}. "
                "No automatic retry is running."
            )
    return blocks


def _owner_refusal(log, cfg, st, rec) -> str:
    """The automatic pass's answer for this claim: a lapsed lease proves no death."""
    owner = OW.latest(log.read_all()).get(rec.holder)
    mine = OS.me(log, RTR.current_harness(cfg))
    return OS.refusal(owner, st.items[rec.item].lease, cfg, mine)


def _admitted_start_items(actions: list[dict]) -> set[str]:
    return {
        row["item"]
        for row in actions
        if row["state"] == "actionable"
        and row["verb"] in {"recover", "resume", "fill"}
        and row.get("item") is not None
    }
