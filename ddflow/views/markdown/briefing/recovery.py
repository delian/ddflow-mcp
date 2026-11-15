"""Recovery, last-prompt, gate-facts and resume lines of the session brief. (split from briefing.py, r-small-files)."""

from __future__ import annotations

from ....config import Config
from ....core.model import State
from ....core.records import GateOutcome
from ....core.textcut import clip
from ....services.gates import (
    pipeline_for,
    required_gates,
)
from ..report import _CAPPED, _HOLDING, _RECOVERY_SHOWN, _UNHELD, _UNMEASURED, recovery_band


def _own_recovery(bands: dict[str, list], item: str) -> list:
    """The focused item's recovery entries, in band order (usually one: a stale_running
    item is exactly the crash this brief resumes)."""
    own = []
    for what, band in bands.items():
        for r in band:
            if r.item == item:
                own.append((what, r))
    return own


def _append_entry(out: list[str], what: str, r, state: State | None, cfg: Config | None) -> None:
    """One recovery entry's name line and, with a live state, its resume status line."""
    out.append(f"- **{r.item}** ({r.kind}, was {r.holder}): {r.advice}")
    if state is not None:
        out.append(_resume_line(state, cfg, r, what))


def _brief_recovery(
    out: list[str],
    recovery: list,
    *,
    state: State | None = None,
    cfg: Config | None = None,
    item: str = "",
) -> list[str]:
    """The RESUME block: the recoverable entries, with what was interrupted and whether
    ddflow has resumed it -- reserved from the section-trimming pass, but capped to half the
    budget by `brief()` (B027549013a), which names the overflow here with a `ddflow recover`
    note (folded B-res-brief-recovery-link). Returns only the lines THIS call appended (not
    the lines ``out`` already held: duck #1).

    When a brief is ABOUT one item AND that item is itself among the recoverable
    entries, the item's own entry renders FIRST and every OTHER entry collapses to one
    count line, so reserving the slice cannot crowd the focused item's own "Current"
    detail into a ``[N more cut]`` (B-brief-recover-eats-budget). An item that has no
    recovery entry of its own keeps the per-band list: those are OTHER items' crashes,
    and warning about them first is the slice's job (DX-recover-brief-slice)."""
    start = len(out)
    bands: dict[str, list] = {_HOLDING: [], _UNMEASURED: [], _UNHELD: []}
    quiet = 0
    capped = 0
    for r in sorted(recovery, key=lambda r: (r.kind, r.item)):
        band = recovery_band(r)
        if band is _CAPPED:
            # Past the measurement cap, after every higher-signal tree was measured: it is
            # still unknown (may hold uncommitted work, never clean), so it must NOT read
            # "nothing to salvage" -- but it is also not the "could not be measured" alarm.
            # Counted as its own note, and `recover` measures every tree.
            capped += 1
        elif band is not None:
            bands[band].append(r)
        else:
            quiet += 1
    count = (
        f"{quiet} leftover(s) with nothing to salvage: `ddflow recover` lists them."
        if quiet
        else ""
    )
    capped_note = (
        f"{capped} tree(s) past the measurement cap (unmeasured — may hold uncommitted "
        f"work): `ddflow recover` measures them."
        if capped
        else ""
    )
    quiet_notes = [n for n in (count, capped_note) if n]
    if not any(bands.values()):
        for note in quiet_notes:
            out += [f"_{note}_", ""]
        return out[start:]
    out += [
        "## ⚠ RESUME: recoverable work found",
        "",
        "Handle these BEFORE starting anything new — a crashed agent's worktree often",
        "holds finished work that exists nowhere else.",
        "",
    ]
    own = _own_recovery(bands, item)
    if own:
        # A brief about the crashed item itself: its own entry first, the rest counted.
        # The item's own entries are capped too (a stray/repeated scan could yield several
        # for one item): the same _RECOVERY_SHOWN bound the every-band loop applies.
        for what, r in own[:_RECOVERY_SHOWN]:
            _append_entry(out, what, r, state, cfg)
        # "other" = entries for a DIFFERENT item: subtract every own entry, not the shown
        # slice, so a repeated own scan is never relabelled as an unrelated recovery.
        others = sum(len(band) for band in bands.values()) - len(own)
        if others:
            label = "entry" if others == 1 else "entries"
            out.append(f"- _{others} other recoverable {label}: `ddflow recover` lists them._")
    else:
        for what, band in bands.items():
            for r in band[:_RECOVERY_SHOWN]:
                _append_entry(out, what, r, state, cfg)
            if len(band) > _RECOVERY_SHOWN:
                more = len(band) - _RECOVERY_SHOWN
                out.append(f"- _{more} more {what}: `ddflow recover` lists them._")
    for note in quiet_notes:
        out.append(f"- _{note}_")
    out.append("")
    return out[start:]


def _last_prompt_of(state: State, rec) -> str:
    """The interrupted holder's last recorded prompt that NAMES THIS ITEM (a prompt on
    another item is that item's context, never borrowed here: duck #1), clipped to one
    line; "" when the holder recorded none for it."""
    holder = rec.holder if rec.holder and rec.holder != "(none)" else ""
    if not holder:
        return ""
    prompts = [
        p
        for s in sorted(state.sessions.values(), key=lambda s: s.started_at)
        if s.agent == holder
        for p in s.prompts
        if p.get("item") == rec.item
    ]
    pick = prompts[-1] if prompts else None
    if not pick:
        return ""
    text = " ".join((pick.get("text") or "").split())
    return clip(text, 90).strip('"') or ""


def _gate_facts(state: State, cfg: Config, item: str) -> str:
    """`gates done: research, rules` and `next gate: implement` for the interrupted
    item: what was left undone is what a fresh agent must know first."""
    it = state.items.get(item)
    if it is None:
        return ""
    pipe = list(pipeline_for(it, cfg))
    needed = set(required_gates(cfg))
    done = [g for g in pipe if GateOutcome.settled(it.gate_outcome(g), g in needed)]
    next_up = next(
        (g for g in pipe if not GateOutcome.settled(it.gate_outcome(g), g in needed)), ""
    )
    facts = []
    if done:
        facts.append("gates done: " + ", ".join(done))
    if next_up:
        facts.append("next gate: " + next_up)
    return " · ".join(facts)


def _resume_line(state: State, cfg: Config, r, what: str) -> str:
    """One indented line per entry: ddflow has NOT resumed it (its safe pass records, it
    never takes over a tree that may hold work: D-orphan-recovery), and what the item
    still owes. `r.advice` already says the exact command. The status is keyed to the
    BAND the entry renders in (the same `recovery_band` truth the line above shows), so
    the words can never contradict the line they sit under whatever the raw flags say
    (duck #4/#5: a held entry cannot be described as unheld, and vice versa)."""
    bits = _gate_facts(state, cfg, r.item) if cfg is not None else ""
    prompt = _last_prompt_of(state, r)
    if prompt:
        bits = (
            (bits + ' · last prompt: "' + prompt + '"') if bits else 'last prompt: "' + prompt + '"'
        )
    if what == _UNHELD:
        # Nobody holds the RUNNING item RIGHT NOW (the schedule's own predicate): the
        # "was <holder>" above names the lost holder, "now" says no claim is live.
        status = "NOT resumed: nobody holds it now — the claim command above takes it over"
    elif what == _UNMEASURED:
        status = (
            "NOT resumed: COULD NOT MEASURE — treat it as holding work until one answer decides"
        )
    else:
        status = "NOT resumed: ddflow applies only safe actions, this one is not safe — one answer decides"
    return status + (" · " + bits if bits else "")
