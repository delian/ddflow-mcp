"""How long a recorded gate run queued elapsed (B1d51fb9da1), and how many tests it counted
(B0bfa32c361), for `gate status`."""

from __future__ import annotations

from .reasons import _unavailable_reasons


def _queued_notes(it, rows) -> dict[str, str]:
    """gate -> how long its recorded run queued (host lock or admission slot), of its elapsed
    time. Only a run that recorded a positive ``waited_s``: an older log says nothing."""
    out: dict[str, str] = {}
    for g, _o in rows:
        rec = it.gates.get(g)
        ev = (rec.evidence or {}) if rec is not None else {}
        w, took = ev.get("waited_s"), ev.get("elapsed_s")
        if isinstance(w, int | float) and not isinstance(w, bool) and w > 0:
            of = f" of {_mins(took)}" if isinstance(took, int | float) else ""
            out[g] = f"queued {_mins(w)}{of} elapsed"
    return out


_MINUTE_S, _TENS_S, _TENTH_S = 60, 10, 0.1


def _mins(seconds) -> str:
    if seconds < _TENTH_S:
        return f"<{_TENTH_S}s"
    if seconds >= _MINUTE_S:
        return f"{seconds / _MINUTE_S:.0f}m"
    return f"{seconds:.0f}s" if seconds >= _TENS_S else f"{seconds:.1f}s"


def _why_notes(it, rows) -> dict[str, str]:
    """gate -> the note `gate status` shows beside it: its reason when unavailable, partial or
    failed, else how long it queued (a reason wins: it is why the gate has no passing verdict)."""
    notes = _queued_notes(it, rows)
    for g, said in _tests_notes(it, rows).items():
        notes[g] = "  -- ".join(x for x in (said, notes.get(g)) if x)
    return {**notes, **_unavailable_reasons(it, rows)}


def _tests_notes(it, rows) -> dict[str, str]:
    """gate -> how many tests its recorded run counted, or that they were not: nobody is to read
    an exit code as tests that were seen to run. An older record holds no numbers: nothing."""
    out: dict[str, str] = {}
    for g, _o in rows:
        rec = it.gates.get(g)
        ev = (rec.evidence or {}) if rec is not None else {}
        run = ev.get("ci_run")
        held = (run.get("conditions") or {}).get("stages") if isinstance(run, dict) else None
        parts = held if isinstance(held, dict) else {"": {"tests": ev.get("tests")}}
        told = {k: v["tests"] for k, v in parts.items() if isinstance(v, dict) and v.get("tests")}
        unseen = [k for k, n in told.items() if n.get("not_counted")]
        whole = [n for n in told.values() if "collected" in n]
        said = []
        if whole:
            counted, of = (sum(n[k] for n in whole) for k in ("counted", "collected"))
            said.append(f"{counted} of {of} tests counted")
        if unseen:
            where = f" in: {', '.join(unseen)}" if any(unseen) else ""
            said.append(f"TESTS NOT COUNTED{where} (only the exit code says they passed)")
        if said:
            out[g] = "; ".join(said)
    return out
