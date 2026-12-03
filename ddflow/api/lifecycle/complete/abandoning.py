"""`abandon`: stop work without completing, with a recorded reason.

Part of `ddflow.api.lifecycle.complete`."""

from __future__ import annotations

import importlib
from pathlib import Path

from ....config import Config
from ....core import outcome as O
from ....core.model import DONE, REVIEW, State, fold
from ....core.stuck import stuck_edges_to
from ....infra.log._lock import _HELD, _held_key
from ....services import identity as ID
from ....services import leases as L
from ....services.gates import skip_followup as SF
from ....services.lanes.chain_writes import append_prepared_terminals, record_terminal
from ....services.leases.common import _ProvenLog
from ... import items as _items
from ..._base import _load_fresh
from .._common import _require
from .dispose import _dispose


def _abandon_refused(item: str, reason: str, why: str) -> O.Outcome:
    """Built directly: `O.refused(kind, reason, **data)` owns `reason`, so passing the
    abandon reason as a wire field raised TypeError -- `abandon` on a DONE item crashed
    with exit 1 instead of refusing with exit 3, and the refusal text was never shown."""
    return O.Outcome(
        kind="item.abandoned", data={"id": item, "reason": reason}, exit=O.REFUSED, reason=why
    )


def _drop_needed_edges(repo: Path, item: str, stranded, agent: str) -> O.Outcome | None:
    """Drop the edge to ``item`` from every live item that still needs it, or the outcome
    of the first drop that fails (``None`` when every drop landed)."""
    for dep_id, _ in stranded:
        out = _items.update(repo, dep_id, _items.ItemEdit(remove_needs=[item]), agent=agent)
        if out.exit != O.OK:
            return out
    return None


def _abandon_state(repo: Path, agent: str, repoint_to: str, drop_edges: bool, verified_state):
    """Reuse a lock-verified state, or load exactly as an ordinary abandon always has."""
    if verified_state is not None and (repoint_to or drop_edges):
        raise ValueError("a prevalidated abandon cannot repoint or drop dependency edges")
    if verified_state is None:
        return _load_fresh(repo, agent)
    cfg = Config.load(repo)
    log, _who = ID.open_log(repo, cfg, agent, bind_cfg=True)
    return _ProvenLog(log, verified_state), cfg, verified_state


def _abandon_disposal(repo, cfg, log, item: str, cwd, verified_state) -> dict:
    """Dispose normally, unless the recovery transaction delegated disposal to its caller."""
    return {} if verified_state is not None else _dispose(repo, cfg, log, item, cwd)


def _abandon_release(log, item: str, reason: str, verified_state) -> None:
    """Release from a caller-verified snapshot only; always re-decide ordinary ownership."""
    if verified_state is not None:
        # _ProvenLog has projected each own append, including any new claim epochs, so the
        # release is made from CURRENT ownership rather than assigning proof to stale state.
        L.release(log, item, note=f"abandoned: {reason}", verified_state=verified_state)
    else:
        L.release(log, item, note=f"abandoned: {reason}")


def _record_abandonment(log, cfg, st, it, reason: str, verified_state) -> None:
    terminal = ("item.abandoned", it.id, {"reason": reason, "kind": it.kind})
    if hasattr(verified_state, "_recovery_chain_ledger"):
        ledger = verified_state._recovery_chain_ledger
        append_prepared_terminals(log, [terminal], ledger)
        if ledger is not None:
            SF.settle(log, st, cfg, it.id, prepared_ledger=ledger)
            return
    else:
        record_terminal(log, *terminal, chain_ledger=cfg.lanes.chain_ledger)
    SF.settle(log, st, cfg, it.id)


def _abandon_outcome(repo, cfg, log, item, location, verified_state, data) -> O.Outcome:
    """Return outcome plus a documented guarded-disposal continuation for prevalidated state.

    On every successful verified abandonment, the SAME supplied State receives one callable
    ``_deferred_disposal``. Its mandatory companion behavior, outside the original append
    lock, is part of this internal contract; its absence is an error, not a green outcome.
    """
    out = O.Outcome(kind="item.abandoned", data=data)
    if verified_state is not None:

        def finish_disposal() -> None:
            # The scoped proxy belongs ONLY inside the validated transaction. Deferred
            # collection/removal uses the ordinary logger for its own fresh folds and locks.
            if _HELD.get(_held_key(log.lock_path), 0):
                raise RuntimeError("deferred disposal requires the outer append lock released")
            out.data.update(_dispose(repo, cfg, log._log, item, location))

        verified_state._deferred_disposal = finish_disposal
    return out


def abandon(
    repo: Path,
    item: str,
    *,
    reason: str = "",
    force: bool = False,
    repoint_to: str = "",
    drop_edges: bool = False,
    agent: str = "",
    called_from: Path | None = None,
    shell_cwd: Path | None = None,
    verified_state: State | None = None,
) -> O.Outcome:
    """Stop work without completing, with a recorded reason.

    Distinct from `block`: a blocked item is waiting for something and will resume, an
    abandoned one will not. The phase completion check treats only `done` and `abandoned`
    as settled, so an item you decided against stops holding its phase open — which it
    otherwise does forever, since nothing else can ever finish it.

    ``verified_state`` is internal: a caller already in the validated event-log append
    transaction supplies it to avoid another full-log fold. Supplying it also defers disposal
    to that caller immediately after the transaction. Normal callers keep the default load,
    state checks and disposal.
    """
    log, cfg, st = _abandon_state(repo, agent, repoint_to, drop_edges, verified_state)
    it = _require(st, item, "item.abandoned", cfg.lease.grace_s, log.clone_id(create=False))
    if isinstance(it, O.Outcome):
        return it
    if it.state == REVIEW and it.pr and it.pr.state == "open" and not force:
        return _abandon_refused(
            item,
            reason,
            f"{item} has an open request ({it.pr.url}). Abandoning it here leaves that "
            f"request open -- mergeable by anyone, recorded by no one -- and anything "
            f"stacked on it would be re-based onto the target carrying its commits. Close "
            f"the request (`pr sync` then parks it), or --force.",
        )
    if it.state == DONE and not force:
        return _abandon_refused(
            item,
            reason,
            f"{item} is already done; abandoning it would rewrite finished history. "
            f"--force if you really mean it.",
        )
    repointed: list[str] = []
    if repoint_to:
        moved = _rename().repoint(repo, item, repoint_to, agent=agent)
        if moved.exit not in (O.OK, O.NOTHING):
            return moved
        repointed = [e["id"] for e in moved.data.get("edits", [])]
        st = fold(log.read_all(), strict=False)
    stranded = stuck_edges_to(st, item)
    if stranded and not repoint_to and not drop_edges:
        names = ", ".join(i for i, _ in stranded)
        return _abandon_refused(
            item,
            reason,
            f"{item} is still needed by {names}. Re-point them to another id "
            f"(--repoint-to ID) or drop the edge to the abandoned item (--drop-edges), "
            f"so none is left waiting on it.",
        )
    if drop_edges:
        failed = _drop_needed_edges(repo, item, stranded, agent)
        if failed is not None:
            return failed
        stranded = []
    _record_abandonment(log, cfg, st, it, reason, verified_state)
    if it.lease:
        _abandon_release(log, item, reason, verified_state)
    data = {
        "id": item,
        "reason": reason,
        "stranded": [i for i, _ in stranded],
        "drop_edges": [c for _, c in stranded],
        "repointed": repointed,
    }
    data.update(_abandon_disposal(repo, cfg, log, item, (called_from, shell_cwd), verified_state))
    return _abandon_outcome(repo, cfg, log, item, (called_from, shell_cwd), verified_state, data)


def _rename():
    """`api/rename.py`, loaded at call time (it imports the batch engine)."""
    return importlib.import_module("ddflow.api.rename")
