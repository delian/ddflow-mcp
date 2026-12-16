"""The follow-up task a skipped gate files, and how it is settled.

Gated behind `[gates].skip_followup` (`auto` default | `warn` | `off`). One skip of a
gate in the item's pipeline files ONE future task whose scope is only to re-run that gate --
the log entry, the reminder and the effort to re-run the gate, never a repair of the
gate-check code and never a redo of the item's payload. The follow-up is SETTLED --
removed from the queue -- when its item is abandoned (`settle` from `abandon`), the gate
is re-recorded non-skipped (`settle` from `gates.record`), or its item completes with that
gate settled anyway (`settle_completed` from `complete`: a NON-required gate that was
skipped is answered by the skip itself).

A REQUIRED gate that is still skipped when its item completes (a `--force` or approved
completion) is the item's open skip debt: the follow-up outlives the completion until the
gate is re-recorded non-skipped or a person waives it (`ddflow abandon <follow-up>`);
`owed_for` names it for `ddflow verify` (bug B909b7e2666).
"""

from __future__ import annotations

from typing import Any

from ...config import Config
from ...core import ids as IDS
from ...core.model import Item, State
from ...core.records.gates import GateOutcome
from ...infra.log import EventLog
from ...services.items import TaskDraft, add_task
from ..completion._changed import changed_paths
from ..lanes.chain_records import ChainLedger
from ..lanes.chain_writes import append_prepared_terminals, record_terminals
from ..logview import transaction_state
from .defs import required_gates
from .outcomes import status


def _open(st: State, item: str, gate: str = "") -> list[Item]:
    """The follow-up tasks still owed for ``item``: neither removed nor finished.

    ``gate`` narrower than ``item`` names one gate's follow-up; empty means every gate.
    A follow-up that was COMPLETED (done) or dropped is not owed: it was settled, and a
    skip of that gate again must file a fresh one, not read the done one as owed."""
    return [
        i
        for i in st.items.values()
        if i.followup_of == item
        and not i.removed
        and not i.terminal
        and (not gate or i.followup_gate == gate)
    ]


def open_followup(st: State, item: str, gate: str) -> str:
    """The id of the open follow-up re-running ``gate`` on ``item``, or "": what the findings
    an automatic review skip files are linked to (D-skip-at-round-cap-default)."""
    held = _open(st, item, gate)
    return held[0].id if held else ""


def _parent_phase(st: State, it: Item) -> str:
    """The nearest OPEN phase above ``it``, else "": a follow-up sits next to its item in
    the item's own phase, holding nothing open (it is settled when the item settles)."""
    for node in st.ancestors(it.id):
        if node.kind == "phase" and not node.removed:
            return node.id
    return ""


def _followup_id(cfg: Config, item: str, used: Any) -> str:
    """The follow-up's id: `[ids].gate_skip_followup` (`gskip-<item>-<seq>` by default)."""
    return IDS.make(cfg, "gate_skip_followup", used=used, parent=item).id


def _file(log: EventLog, st: State, cfg: Config, it: Item, gate: str) -> tuple[str, str]:
    """File the follow-up for ``it``'s skipped ``gate`` and return ``(filed, note)``.

    The state was folded under the log lock, so "fire once" is decide-then-append."""
    tid = _followup_id(cfg, it.id, IDS.taken(st))
    title = f"Re-run {gate} on {it.id}"
    body = (
        f"Re-run the skipped gate {gate} on {it.id} and record the honest outcome: "
        f"`ddflow gate run {it.id} {gate}` (or skip it again with a reason). The follow-up "
        f"is ONLY the re-run -- do not repair the gate-check code, do not redo {it.id}'s "
        f"payload. Settled automatically when {gate} is re-recorded non-skipped on {it.id} "
        f"or {it.id} is abandoned (a REQUIRED gate's follow-up outlives {it.id}'s "
        f"completion; waive it with `ddflow abandon <this task>`)."
    )
    draft = TaskDraft(
        tid,
        parent=_parent_phase(st, it),
        title=title,
        needs=[],
        globs=[],
        body=body,
        tags=["skip-followup"],
        priority=cfg.schedule.bug_priority,
        extra={"followup_of": it.id, "followup_gate": gate},
    )
    added = add_task(
        log,
        st,
        cfg,
        draft,
        dedupe="a generated gate-skip follow-up: its (item, gate) is its own key",
    )
    if not added.ok:
        # A minted id and a valid phase: only a race could refuse it. The skip still
        # stands; say what happened rather than leaving silence about the follow-up.
        return "", f"no follow-up filed for {gate} on {it.id}: {added.problem}"
    return tid, f"filed follow-up task {tid} to re-run {gate} on {it.id}"


def file_for_skip(log: EventLog, cfg: Config, item: str, gate: str) -> tuple[str, str]:
    """File ONE follow-up for ``item``'s skipped ``gate``; ``(filed, note)``.

    `off` does nothing; `warn` names the follow-up and files none; `auto` files it unless
    one already re-runs that gate on that item (fire once). ``note`` is the sentence for
    the skip's output; empty only under `off`."""
    policy = cfg.gates.skip_followup
    if policy == "off":
        return "", ""
    with transaction_state(log) as st:
        it = st.items.get(item)
        if it is None or it.removed or it.terminal:
            return "", ""
        held = _open(st, item, gate)
        if held:
            return "", f"{held[0].id} already re-runs {gate} on {item}"
        if policy == "warn":
            return "", (
                f"NOTE: {item}.{gate} is skipped; [gates].skip_followup = 'warn' "
                f"reports it and files no follow-up to re-run it"
            )
        return _file(log, st, cfg, it, gate)


def settle(
    log: EventLog,
    st: State,
    cfg: Config,
    item: str,
    gate: str = "",
    *,
    prepared_ledger: ChainLedger | None = None,
) -> list[str]:
    """Settle the follow-up task(s) bound to ``item`` (one gate's when ``gate`` is given)
    by removing them from the queue: the item is being abandoned or completed, or ``gate``
    has been re-recorded non-skipped, so the follow-up's only job is done elsewhere.

    Recovery already verified its ledger snapshot and applied the abandonment to it
    under the append lock. Reuse that ledger for the follow-ups in the same transaction."""
    if cfg.gates.skip_followup == "off":
        return []
    ids = [i.id for i in _open(st, item, gate)]
    if not ids:
        return []
    why = (
        f"settled: its item {item} settled"
        if not gate
        else f"settled: {gate} re-recorded non-skipped on {item}"
    )
    _record_settled(log, cfg, ids, why, prepared_ledger=prepared_ledger)
    return ids


def _owed_after_completion(cfg: Config, it: Item, followup: Item) -> bool:
    """True when ``followup`` re-runs a REQUIRED gate that ``it`` still has skipped (or
    otherwise unsettled): a completion over it left a debt, not a settled gate."""
    gate = followup.followup_gate
    return gate in required_gates(cfg) and not GateOutcome.settled(it.gate_outcome(gate), True)


def settle_completed(log: EventLog, st: State, cfg: Config, item: str) -> list[str]:
    """Settle ``item``'s follow-ups when ``item`` completes, EXCEPT those owed: the
    follow-up of a required gate still skipped survives until the gate is re-recorded
    non-skipped or a person waives it. Returns the ids removed."""
    it = st.items.get(item)
    if it is None or cfg.gates.skip_followup == "off":
        return []
    ids = [f.id for f in _open(st, item) if not _owed_after_completion(cfg, it, f)]
    _record_settled(log, cfg, ids, f"settled: its item {item} settled")
    return ids


def _record_settled(
    log: EventLog,
    cfg: Config,
    ids: list[str],
    reason: str,
    *,
    prepared_ledger: ChainLedger | None = None,
) -> None:
    rows = (("task.removed", item, {"reason": reason}) for item in ids)
    if prepared_ledger is not None:
        append_prepared_terminals(log, rows, prepared_ledger)
        return
    record_terminals(log, rows, chain_ledger=cfg.lanes.chain_ledger)


def owed_for(st: State, cfg: Config, item: str) -> list[Item]:
    """The open follow-ups of ``item`` that re-run a REQUIRED gate it still has unsettled:
    the skip debt a completion over a skipped gate left. `ddflow verify <item>` names them."""
    it = st.items.get(item)
    if it is None:
        return []
    return [f for f in _open(st, item) if _owed_after_completion(cfg, it, f)]


def record_side_effect(
    log: EventLog, st: State, cfg: Config, item: str, gate: str, skipped: bool
) -> str:
    """File a follow-up for an in-pipeline skip, or settle one on a non-skip."""
    if skipped:
        it = st.items.get(item)
        if it is None or cfg.gates.skip_followup == "off":
            return ""
        gate_status = status(st, cfg, item, diff=lambda: changed_paths(log.root, it), repo=log.root)
        if gate not in gate_status.pipeline:
            return ""
        _, note = file_for_skip(log, cfg, item, gate)
        return note
    if settled := settle(log, st, cfg, item, gate):
        return f"settled the follow-up re-running {gate}: {', '.join(settled)}"
    return ""
