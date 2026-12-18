"""A claim turned away: the claim guards asked before the lease, and the wait it records.

* `_early_refusal`: the first claim guard that refuses (`services/claimguards`).
* `_refused_early`: that refusal, with the notes of the guards before it.
* `_record_waiting`: a claim refused for a live lease, or in line behind a waiter, is a wait.
"""

from __future__ import annotations

from pathlib import Path

from ...adapters.clock import DEFAULT as CLOCK
from ...core import outcome as O
from ...services import claimguards as GD
from ...services import waiting as WG
from ...services.leaseclock import localize
from ...services.logview import transaction_state
from .claim_line import _with_notes


def _record_waiting(log, cfg, item: str, want, queue: bool) -> str:
    """A claim refused for a live lease, or queued behind a waiter, is recorded as waiting (`services.waiting`): it
    returns at once, holding nothing. The sentence it adds to the refusal."""
    with transaction_state(log) as state:
        now = CLOCK.wall()
        st = localize(state, log, now)
        it = st.items.get(item)
        if it is None:
            return ""
        globs = list(want if want is not None else it.globs)
        rec = WG.register(log, cfg, st, item, log.agent_id, globs, now, queue=queue)
    if rec is None:
        return ""
    # An item blocked by its OWN lease is not waiting for itself: another agent holds it.
    who = ", ".join(
        f"its lease held by {o['holder']}" if o["item"] == item else f"{o['item']} ({o['holder']})"
        for o in rec["on"]
    )
    return f"\n\nRecorded: {item} is waiting for {who}."


def _refused_early(
    log, cfg, item: str, want, queue: bool, early: O.Outcome, notes: list
) -> O.Outcome:
    """A guard's refusal, with the notes of the guards before it; in line behind a waiter is
    a wait too."""
    if early.data.get("queued_behind"):
        _record_waiting(log, cfg, item, want, queue)
    return _with_notes(early, notes)


def _early_refusal(
    repo: Path, cfg, events, st, item: str, want, me: str, *, force: bool, held_before: bool
) -> tuple[O.Outcome | None, list]:
    """``(refusal, notes)``: a claim turned away before it asks for the lease: the first claim guard that refuses
    (`services/claimguards`: looping, queued behind a waiter, files reserved for one in line, and
    whatever a feature registers in its own `claim_guard_*.py`)."""
    return GD.run(
        GD.ClaimContext(repo, cfg, events, st, item, want, me, force=force, held_before=held_before)
    )
