"""`pins regenerate` for DERIVED pins: no approval, proved by the recipe's own check
(PIN-derived-auto). Application layer; the pure rules are `services.pins_derived`."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from ..core import clock
from ..core import outcome as O
from ..services import pins as PN
from ..services import pins_derived as PD
from ..services import pins_written as PW
from . import pin_evidence as PEV
from ._base import _load


@dataclass(frozen=True)
class Derived:
    """``outcome`` is the verdict of the derived part; ``done`` says nothing else is in scope
    (every selected recipe was derived, or the run was refused), so the caller returns it."""

    outcome: O.Outcome
    done: bool


def _selection(only: str, all_pins) -> set[str] | None:
    """The recipe names a call selects (None = every recipe)."""
    if isinstance(all_pins, tuple):
        return set(all_pins)
    return {only} if only else None


def _restore(repo: Path, before: dict[str, bytes | None], after: dict[str, bytes | None]) -> None:
    """Put every file the run touched back as it was: changed and deleted ones are rewritten
    (parents recreated), ones the run created are removed."""
    for name in {*before, *after}:
        old = before.get(name)
        target = Path(repo) / name
        if old is None:
            target.unlink(missing_ok=True)
        elif after.get(name) != old:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(old)


def _rows(rep) -> list[dict]:
    return [
        {
            "name": p.name,
            "files": list(p.files),
            "stale": p.stale,
            "regenerated": p.regenerated,
            "error": p.error,
        }
        for p in rep.pins
    ]


def _hand_edit_refusal(before: dict[str, bytes | None]) -> O.Outcome | None:
    """The refusal when a generated region of a derived file was edited by hand."""
    for name, raw in before.items():
        bad = PD.hand_edited(raw.decode("utf-8", "replace")) if raw else []
        if bad:
            return O.refused(
                "pins",
                f"{name}: the generated region {', '.join(bad)} was edited by hand (its body "
                "no longer matches its sha). Move the edit outside the region: a person "
                "decides whether it is discarded",
            )
    return None


def _failure(rep) -> str:
    return rep.problem or "; ".join(
        f"{p.name}: {p.error or p.unavailable}" for p in (*rep.failed, *rep.unavailable)
    )


def _unproven(proof, leaked: list[str]) -> str:
    """Why the re-recorded output cannot stand ("" when it can)."""
    if leaked:
        return f"changed text outside the generated region of {', '.join(leaked)}"
    if proof.stale or proof.failed or proof.unavailable or proof.problem:
        return "the recipe's own check does not accept the regenerated output"
    return ""


def _run_trouble(repo: Path, rep, before: dict[str, bytes | None], files) -> O.Outcome | None:
    """The outcome when the regeneration itself did not go through, else None. A run that could
    not take the tree wrote nothing, so nothing is undone; a failed one is put back."""
    wrote = any(p.regenerated for p in rep.pins)
    if rep.unavailable and not rep.problem and not rep.failed and not wrote:
        why = "; ".join(f"{p.name}: {p.unavailable}" for p in rep.unavailable)
        return O.nothing("pins", f"could not finish: {why}", pins=_rows(rep))
    if rep.problem or rep.failed or rep.unavailable:
        _restore(repo, before, PD.read_all(repo, files))  # a failed run leaves nothing half done
        return O.failed("pins", _failure(rep), pins=_rows(rep))
    return None


def route(
    primary: Path, repo: Path, cfg, *, only: str, all_pins, agent: str, on_progress=None, tick=None
) -> Derived | None:
    """Re-record the stale DERIVED pins of the call's scope without an approval; None when no
    derived recipe is in scope (or the recipes file is not the primary checkout's own)."""
    trusted = PEV.trusted_recipes(primary, repo, cfg)
    if trusted is None:
        return None
    sel = _selection(only, all_pins)
    scope = [r for r in trusted if sel is None or r.name in sel]
    derived = [r for r in scope if PD.is_derived(r.name, cfg.pins.derived, cfg.pins.behavioural)]
    if not derived:
        return None
    done = len(derived) == len(scope)
    files = [f for r in derived for f in r.files]
    before = PD.read_all(repo, files)
    if (refusal := _hand_edit_refusal(before)) is not None:
        return Derived(refusal, True)
    digests = PW.snapshot(repo, files)
    rep = PN.regenerate(repo, cfg, recipes=derived, tick=tick, on_progress=on_progress)
    if (bad := _run_trouble(repo, rep, before, files)) is not None:
        return Derived(bad, True)
    redone = [p.name for p in rep.pins if p.regenerated]
    if not redone:
        return Derived(O.nothing("pins", "no derived pin is stale", pins=_rows(rep)), done)
    proof = PN.regenerate(repo, cfg, recipes=derived, check=True)
    after = PD.read_all(repo, files)
    if why := _unproven(proof, PD.outside_changed(before, after)):
        _restore(repo, before, after)
        return Derived(
            O.failed(
                "pins", f"derived pins undone: {why}; a person re-records them", pins=_rows(rep)
            ),
            True,
        )
    PW.record(primary, PW.written(repo, digests, files))
    _record(primary, agent, redone, sorted(k for k, v in after.items() if before.get(k) != v))
    return Derived(O.ok("pins", pins=_rows(rep), derived=redone), done)


def _record(primary: Path, agent: str, names: list[str], changed: list[str]) -> None:
    """The `pins.regenerated` event, on the agent's one claimed item (else `pins`)."""
    log, cfg, st = _load(primary, agent)
    now = clock.now_utc().timestamp()
    held = [
        i.id
        for i in st.items.values()
        if i.lease is not None
        and i.lease.holder == log.agent_id
        and i.lease.live(now, cfg.lease.grace_s)
    ]
    log.append(
        "pins.regenerated",
        held[0] if len(held) == 1 else "pins",
        {"recipes": names, "files": changed, "proved": "check", "agent": log.agent_id},
    )


def agent_route(verb: str, check: bool, after_merge: bool, by_agent: bool) -> bool:
    """Is this a regeneration an agent re-records (the pins-are-stale gate's case)?
    ``by_agent``: the caller passed an approval or is an agent (the call to `agent_marker` stays
    at the gated site, which `services/approvals/sites.py` lists)."""
    return verb == "regenerate" and not check and not after_merge and by_agent


def first(primary, repo, cfg, only, all_pins, agent, on_progress, tick_of) -> O.Outcome | None:
    """The outcome of re-recording the DERIVED pins in scope when nothing else is in scope,
    else None: the approval route goes on for the rest."""
    got = route(
        primary, repo, cfg, only=only, all_pins=all_pins, agent=agent,
        on_progress=on_progress, tick=tick_of(primary, agent),
    )  # fmt: skip
    return got.outcome if got is not None and got.done else None
