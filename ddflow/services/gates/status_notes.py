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
    failed, else how long it queued (a reason wins: it is why the gate has no passing verdict);
    before either, how many tests it counted."""
    notes = {**_queued_notes(it, rows), **_unavailable_reasons(it, rows)}
    counted = {g: said for g, _o in rows if (said := _tests_note(it.gates.get(g)))}
    return {
        **notes,
        **{g: "  -- ".join(filter(None, (c, notes.get(g)))) for g, c in counted.items()},
    }


def _tests_note(rec) -> str:
    """How many tests a recorded run counted, or that they were not: nobody is to read an exit code
    as tests that were seen to run. "" for a record without numbers (an older one)."""
    whole = [n for n in _test_numbers(rec).values() if "collected" in n]
    said = []
    if whole:
        counted, of = (sum(n[k] for n in whole) for k in ("counted", "collected"))
        said.append(f"{counted} of {of} tests counted")
    if (where := _uncounted_tests(rec)) is not None:
        stages = f" in: {where}" if where else ""
        said.append(f"TESTS NOT COUNTED{stages} (only the exit code speaks for them)")
    return "; ".join(said)


def _uncounted_tests(rec) -> str | None:
    """The stages of a recorded run that say `not_counted` ("" for a gate without stages), or None."""
    unseen = [stage for stage, n in _test_numbers(rec).items() if n.get("not_counted")]
    return ", ".join(filter(None, unseen)) if unseen else None


def _test_numbers(rec) -> dict[str, dict]:
    """stage -> its `counts.tally` numbers; a gate that is no ci run has one stage, ""."""
    ev = (rec.evidence or {}) if rec is not None else {}
    run = ev.get("ci_run")
    held = (run.get("conditions") or {}).get("stages") if isinstance(run, dict) else None
    parts = held if isinstance(held, dict) else {"": {"tests": ev.get("tests")}}
    return {
        k: v["tests"]
        for k, v in parts.items()
        if isinstance(v, dict) and isinstance(v.get("tests"), dict)
    }
