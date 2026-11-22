"""`ddflow metrics contention`: lease refusal grouped by contended glob, and the
split/hot-file research trigger with exponential backoff.

A `lease.waiting` event is the record of a claim, or of a widening (`update --globs`, i.e.
committing the claim to more files), that was refused because another live lease already held
files it asked for. Every NON-EMPTY ask is one refusal per contended glob the record's `on`
edges name. The refusing kind is derived from the ask: `claim` (no lease yet) or `commit`
(a widening under an existing lease). An empty ask (`globs` and `on` empty) is a withdrawal,
never a refusal.

The trigger files a `DX-split-hot-file-<glob>-<kind>` research task once a (glob, refusing
kind) signature's refusals reach ``[metrics].contention_threshold``, with EXPONENTIAL BACKOFF
so an unsolvable chokepoint is not re-researched every time it trips. Each signature's window
walks between ``contention_backoff_min_s`` (don't research too often) and
``contention_backoff_max_s`` (don't research forever). The window is DERIVED from the log,
never stored (a signature's history IS its research task's records):

* a `task.added` for the signature's research task is a filed round;
* a `research.recorded` REFUTED note on that task is a NEGATIVE result (no solution found)
  -- every negative result doubles the window (min * 2^rounds, capped at max), and the note is
  the record that stops the identical investigation being repeated;
* a `worktree.merged` for that task is a LANDED FIX -- it resets the walk to the lower bound.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Any

from ...adapters.digest import of_obj
from ...config import Config
from ...core import clock
from ...core.events import Event

#: The two ways a lease ask is refused, told apart by whether the ask had a lease already.
CLAIM = "claim"
COMMIT = "commit"
REFUSE_KINDS = (CLAIM, COMMIT)

#: A research note's verdict that records "no solution found" for a signature's round.
NEGATIVE_VERDICT = "REFUTED"

_ID_SEP = re.compile(r"[^A-Za-z0-9]+")


def dx_task_id(glob: str, kind: str) -> str:
    """The deterministic research-task id of a (glob, refusing kind) signature: a stable key
    the trigger and the researcher both file against, so a fired round and its outcome can be
    read back from the log.

    A short fingerprint of the RAW glob is appended to the readable slug: two globs that
    slug alike (`src/a.py` and `src-a.py`, or case-distinct paths) must not share a round's
    history, or a negative result for one would suppress research for the other."""
    slug = _ID_SEP.sub("-", glob).strip("-").lower() or "glob"
    return f"DX-split-hot-file-{slug}-{kind}-{of_obj(glob, length=8)}"


def window_s(cfg: Config, rounds: int) -> int:
    """The per-signature window after `rounds` negative results: the lower bound doubled per
    round, clamped to the upper bound (r-bounded-everything: the walk cannot research forever)."""
    low = max(1, int(cfg.metrics.contention_backoff_min_s))
    high = max(low, int(cfg.metrics.contention_backoff_max_s))
    return min(high, low * (2 ** max(0, rounds)))


def refusals(events: Sequence[Event], floor: float | None = None) -> list[dict[str, Any]]:
    """One row per contended glob of every non-empty `lease.waiting` ask (since `floor`)."""
    rows: list[dict[str, Any]] = []
    for ev in events:
        if ev.kind != "lease.waiting":
            continue
        at = clock.epoch(ev.ts)
        if floor is not None and at < floor:
            continue
        data = ev.data if isinstance(ev.data, dict) else {}
        edges = [dict(o) for o in data.get("on", []) if isinstance(o, dict)]
        if not edges:
            continue  # an empty ask is a withdrawal, never a refusal
        kind = CLAIM if not data.get("lease_event") else COMMIT
        for edge in edges:
            pair = edge.get("pair")
            glob = ""
            if isinstance(pair, list) and pair:
                glob = str(pair[1] or pair[0] or "")
            if not glob:
                continue  # an item-level hold names no glob
            rows.append(
                {
                    "glob": glob,
                    "kind": kind,
                    "item": ev.subject,
                    "holder": str(edge.get("holder") or data.get("holder") or ev.agent),
                    "at": at,
                }
            )
    rows.sort(key=lambda r: (r["glob"], r["kind"], r["at"]))
    return rows


def group(rows: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """Refusal rows folded into one entry per (glob, kind) signature, most refused first."""
    folded: dict[tuple[str, str], dict[str, Any]] = {}
    for r in rows:
        key = (r["glob"], r["kind"])
        b = folded.get(key)
        if b is None:
            b = folded[key] = {
                "glob": r["glob"],
                "kind": r["kind"],
                "refusals": 0,
                "items": set(),
                "first_at": r["at"],
                "last_at": r["at"],
            }
        b["refusals"] += 1
        b["items"].add(r["item"])
        b["first_at"] = min(b["first_at"], r["at"])
        b["last_at"] = max(b["last_at"], r["at"])
    out = [
        {
            "glob": g,
            "kind": k,
            "refusals": b["refusals"],
            "items": sorted(b["items"]),
            "first_at": b["first_at"],
            "last_at": b["last_at"],
        }
        for (g, k), b in folded.items()
    ]
    out.sort(key=lambda r: (-r["refusals"], r["glob"], r["kind"]))
    return out


def _history(events: Sequence[Event], task_id: str) -> tuple[list[float], list[float], list[float]]:
    """A signature's research history, oldest first: (filed, landed, negative) epoch seconds."""
    filed: list[float] = []
    landed: list[float] = []
    negative: list[float] = []
    for ev in events:
        data = ev.data if isinstance(ev.data, dict) else {}
        if ev.subject == task_id:
            if ev.kind == "task.added":
                filed.append(clock.epoch(ev.ts))
            elif ev.kind == "worktree.merged":
                landed.append(clock.epoch(ev.ts))
        elif ev.kind == "research.recorded" and str(data.get("item") or "") == task_id:
            if data.get("verdict") == NEGATIVE_VERDICT:
                negative.append(clock.epoch(ev.ts))
    return sorted(filed), sorted(landed), sorted(negative)


def backoff(
    events: Sequence[Event],
    cfg: Config,
    glob: str,
    kind: str,
    now: float,
) -> dict[str, Any]:
    """A signature's derived backoff state at `now`: the window, how many negative results it
    has walked through, when research may next fire, and whether it fires NOW.

    Pure: the state is read from the signature's own records, so a test freezes `now` and pins
    it. A landed fix after the negatives resets the walk; a further negative doubles it again."""
    task = dx_task_id(glob, kind)
    filed, landed, negative = _history(events, task)
    landed_at = landed[-1] if landed else 0.0
    after = [t for t in negative if t > landed_at]
    rounds = len(after)
    win = window_s(cfg, rounds)
    actions = [*filed, *landed, *negative]
    last = max(actions) if actions else 0.0
    next_at = last + win if actions else 0.0
    return {
        "glob": glob,
        "kind": kind,
        "task": task,
        "research_count": rounds,
        "window_s": win,
        "next_at": next_at,
        "fired": now >= next_at,
    }


def build(
    events: Sequence[Event],
    cfg: Config,
    now: float,
    since: float | None,
) -> dict[str, Any]:
    """The contention report: refusals grouped by (glob, kind), and the research due to fire."""
    rows = refusals(events, since)
    grouped = group(rows)
    threshold = max(0, int(cfg.metrics.contention_threshold))
    top = int(cfg.metrics.top)
    due: list[dict[str, Any]] = []
    for sig in grouped:
        if sig["refusals"] < threshold:
            continue
        b = backoff(events, cfg, sig["glob"], sig["kind"], now)
        if b["fired"]:
            due.append(
                {
                    "glob": b["glob"],
                    "kind": b["kind"],
                    "refusals": sig["refusals"],
                    "task": b["task"],
                    "research_count": b["research_count"],
                    "window_s": b["window_s"],
                }
            )
    return {
        "refusals": len(rows),
        "signatures": len(grouped),
        "by_glob": grouped[:top] if top > 0 else grouped,
        "threshold": threshold,
        "due": due,
        "since": since,
        "now": now,
    }


def has_figures(data: dict[str, Any]) -> bool:
    return bool(data["refusals"])


def text(data: dict[str, Any]) -> str:
    """The report for a terminal."""
    if not data["refusals"]:
        return "no claim or commit was refused on a contended glob in the window"
    lines = [
        f"contended refusals: {data['refusals']} across {data['signatures']} (glob, kind) signatures",
        "by (glob, kind):",
    ]
    lines += [
        f"  {r['glob']:<40} {r['kind']:<7} {r['refusals']:>5} refusals" for r in data["by_glob"]
    ]
    if data["due"]:
        lines += [
            f"split/hot-file research due (>= {data['threshold']} refusals, past the backoff window):"
        ]
        lines += [
            f"  {r['task']}  ({r['glob']}, {r['kind']}, window {r['window_s']}s)"
            for r in data["due"]
        ]
    else:
        key = "split/hot-file research is due"
        lines.append(f"no {key}")
    return "\n".join(lines)
