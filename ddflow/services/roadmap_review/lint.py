"""The findings engine of the roadmap review (RR-lint, D-roadmap-review-modes).

`lint` reads a SNAPSHOT (`snapshot.snapshot`) and does no I/O, like `services.planlint`, which it
REUSES for the overlap, no-globs, stale-reference, priority and body-reference checks. It adds the
four allow-listed MECHANICAL classes (see `classes`) and the phase check, and gives every finding
its class from its kind: an overlap is a proposal and can never be mechanical, however obvious its
direction (a new dependency between tasks changes intent).

A would-be mechanical finding on a claimed item is not dropped: it is `skipped` with the reason, so
the report says what a later review will retry. Proposals are capped PER KIND in the report
(`max_per_kind`; every count is kept and the cut is named in `notes`); mechanical findings are never
cut, because the apply step bounds those itself (`[roadmap].max_mechanical`).
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from .. import planlint as PL
from .. import priority as PRI
from .. import waves as WV
from . import classes as C
from . import snapshot as S

Band = Callable[[str, tuple[str, ...]], str]
Snap = Mapping[str, Mapping[str, Any]]

#: The most hops a chain of recorded renames is followed (a rename of a rename of ...).
MAX_RENAME_HOPS = 8


@dataclass
class Report:
    findings: list[C.Finding] = field(default_factory=list)
    #: How many live work items were linted.
    items: int = 0
    #: Every finding per kind, BEFORE the per-kind cap.
    counts: dict[str, int] = field(default_factory=dict)
    #: What the review could not do or cut, in words (never silence).
    notes: list[str] = field(default_factory=list)

    def of(self, cls: str) -> list[C.Finding]:
        return [f for f in self.findings if f.cls == cls]

    @property
    def by_class(self) -> dict[str, int]:
        c = Counter(f.cls for f in self.findings)
        return {k: c.get(k, 0) for k in C.CLASSES}

    def as_dict(self) -> dict[str, Any]:
        return {
            "items": self.items,
            "by_class": self.by_class,
            "counts": dict(sorted(self.counts.items())),
            "notes": list(self.notes),
            "findings": [f.as_dict() for f in self.findings],
        }


# -- mechanical classes ---------------------------------------------------------------------


def _skipped(f: C.Finding, why: str) -> C.Finding:
    return C.Finding(f.kind, C.CLS_SKIPPED, f.ids, f.detail, f.evidence, f.op, why)


def _gated(
    snap: Snap, ids: Iterable[str], kind: str, allowed: tuple[str, ...], f: C.Finding
) -> C.Finding:
    """`f` as its class says, or skipped when a mechanical change would touch a claimed item."""
    f = C.Finding(f.kind, C.classify(kind, allowed), f.ids, f.detail, f.evidence, f.op)
    if f.cls != C.CLS_MECHANICAL:
        return f
    held = [i for i in ids if snap[i].get("claimed")]
    return (
        _skipped(f, f"{', '.join(held)} is claimed or has a branch: never changed mechanically")
        if held
        else f
    )


def stale_needs(snap: Snap, scope: list[str], allowed: tuple[str, ...]) -> list[C.Finding]:
    out = []
    for pl in PL.stale_needs(snap, scope):
        iid, dep = pl.ids
        state = snap[dep]["state"] if dep in snap else "missing (no such item)"
        f = C.Finding(
            "stale_needs",
            C.CLS_MECHANICAL,
            (iid, dep),
            f"{iid} needs {dep}, which is {state.split(' ')[0]}: the edge is already satisfied",
            f"{dep} is {state}",
            {"op": "needs_remove", "id": iid, "dep": dep},
        )
        out.append(_gated(snap, [iid], "stale_needs", allowed, f))
    return out


def _norm(text: Any) -> str:
    return " ".join(str(text).lower().split())


def exact_duplicates(snap: Snap, scope: list[str], allowed: tuple[str, ...]) -> list[C.Finding]:
    """Open tasks identical in kind, phase, title, body, globs and needs (case and spacing
    aside). The OLDEST is the survivor; each newer one is abandoned to it."""
    groups: dict[tuple, list[str]] = {}
    for iid in scope:
        d = snap[iid]
        if not _norm(d["title"]):
            continue
        key = (
            d["kind"],
            d.get("parent", ""),
            _norm(d["title"]),
            _norm(d["body"]),
            tuple(sorted(d["globs"])),
            tuple(sorted(d["needs"])),
        )
        groups.setdefault(key, []).append(iid)
    out = []
    for ids in groups.values():
        if len(ids) <= 1:
            continue
        ids.sort(key=lambda i: (snap[i].get("created_at") or "~", i))
        keep = ids[0]
        for dup in ids[1:]:
            older = bool(snap[keep].get("created_at")) and (
                snap[keep]["created_at"] < (snap[dup].get("created_at") or "")
            )
            f = C.Finding(
                "exact_duplicate",
                C.CLS_MECHANICAL,
                (dup, keep),
                f"{dup} repeats {keep} word for word (title, body, globs, needs)",
                f"same title, body, globs and needs; {keep} was filed "
                f"{snap[keep].get('created_at') or 'at an unknown time'}, {dup} "
                f"{snap[dup].get('created_at') or 'at an unknown time'}",
                {"op": "abandon", "id": dup, "repoint_to": keep},
            )
            f = _gated(snap, [dup, keep], "exact_duplicate", allowed, f)
            if f.cls == C.CLS_MECHANICAL and not older:
                f = _skipped(f, f"{keep} is not provably older than {dup}")
            out.append(f)
    return out


def _renames(moves: Sequence[Mapping[str, Any]]) -> dict[str, tuple[str, str]]:
    """old path -> (new path, sha) for the recorded one-to-one renames: a path with two
    different destinations was split, and splitting is not a rename."""
    dest: dict[str, set[str]] = {}
    sha: dict[str, str] = {}
    for m in moves:
        if m.get("how") == "unavailable":
            continue
        old, new = m.get("old"), m.get("new")
        if not isinstance(old, str) or not old:
            continue
        if m.get("how") == "split" or (isinstance(new, (list, tuple)) and len(new) != 1):
            dest.setdefault(old, set()).add("")  # a split poisons the path, however recorded
            continue
        if isinstance(new, (list, tuple)):
            new = new[0]
        if not isinstance(new, str) or not new or old == new:
            continue
        if new.startswith(old.rstrip("/") + "/"):
            continue  # a path moved INTO itself is a split, not a rename: nothing to follow
        dest.setdefault(old, set()).add(new)
        sha[old] = str(m.get("sha", ""))
    return {o: (next(iter(n)), sha[o]) for o, n in dest.items() if len(n) == 1 and "" not in n}


def _follow(glob: str, renames: Mapping[str, tuple[str, str]]) -> tuple[str, list[str]]:
    start = glob
    shas: list[str] = []
    seen = {glob}
    for _ in range(MAX_RENAME_HOPS):
        hits = [o for o in renames if glob == o or glob.startswith(o.rstrip("/") + "/")]
        if not hits:
            break
        old = max(hits, key=len)  # the most specific rename wins, whatever the record order
        new, sha = renames[old]
        glob = new.rstrip("/") + glob[len(old.rstrip("/")) :]
        if glob in seen:  # a cycle of renames (a -> b, b -> a): no net move to report
            return start, []
        seen.add(glob)
        shas.append(f"{old} -> {new} ({sha[:12] or 'no sha'})")
    return glob, shas


def moved_globs(
    snap: Snap, scope: list[str], allowed: tuple[str, ...], moves: Sequence[Mapping[str, Any]]
) -> list[C.Finding]:
    renames = _renames(moves)
    if not renames:
        return []
    out = []
    for iid in scope:
        before = list(snap[iid]["globs"])
        after: list[str] = []
        why: list[str] = []
        for g in before:
            new, shas = _follow(g, renames)
            why += shas
            if new not in after:
                after.append(new)
        if after == before:
            continue
        f = C.Finding(
            "moved_globs",
            C.CLS_MECHANICAL,
            (iid,),
            f"{iid} globs name a path that moved: {', '.join(g for g in before if g not in after)}",
            "recorded rename: " + "; ".join(dict.fromkeys(why)),
            {"op": "globs", "id": iid, "before": before, "after": after},
        )
        out.append(_gated(snap, [iid], "moved_globs", allowed, f))
    return out


def wave_restamp(
    snap: Snap, scope: list[str], allowed: tuple[str, ...], edits: Sequence[Mapping[str, Any]]
) -> list[C.Finding]:
    """One finding per incomplete task whose `wave:N` tag is out of date (`services.waves.plan`
    already knows the minimal edit). A phase is never stamped, so its entries are not ours."""
    inscope = set(scope)
    out = []
    for e in edits:
        iid = e.get("id")
        if iid not in inscope:
            continue
        add, rem = list(e.get("add_tags", [])), list(e.get("remove_tags", []))
        f = C.Finding(
            "wave_restamp",
            C.CLS_MECHANICAL,
            (iid,),
            f"{iid}'s wave tag is out of date: {', '.join(rem) or 'none'} -> {', '.join(add) or 'none'}",
            "derived from the dependency graph (`ddflow waves --check`)",
            {"op": "tags", "id": iid, **({"add_tags": add} if add else {}), **({"remove_tags": rem} if rem else {})},
        )  # fmt: skip
        out.append(_gated(snap, [iid], "wave_restamp", allowed, f))
    return out


# -- proposals ------------------------------------------------------------------------------


def _proposal(pl: PL.Finding) -> C.Finding:
    """A planlint finding as a proposal. The op is the change the operator would approve; a
    finding whose direction no rule picks carries none."""
    op: dict[str, Any] | None = None
    if pl.fix and "needs_add" in pl.fix:
        later, earlier = pl.fix["needs_add"]
        op = {"op": "needs_add", "id": later, "dep": earlier}
    elif pl.fix and "priority" in pl.fix:
        op = {"op": "priority", "id": pl.ids[0], "priority": int(pl.fix["priority"])}
    return C.Finding(pl.kind, C.classify(pl.kind), pl.ids, pl.detail, "", op)


def finished_phases(snap: Snap) -> list[C.Finding]:
    """An open phase whose every task is done or abandoned: proposed for completion (a gated
    act the review never performs)."""
    children: dict[str, list[str]] = {}
    for iid, d in snap.items():
        if d.get("parent"):
            children.setdefault(d["parent"], []).append(iid)
    out = []
    for pid, d in sorted(snap.items()):
        kids = children.get(pid, [])
        if d["kind"] != "phase" or d["terminal"] or not kids:
            continue
        if all(snap[k]["terminal"] for k in kids):
            out.append(
                C.Finding(
                    "phase_finished",
                    C.CLS_PROPOSAL,
                    (pid,),
                    f"{pid} has {len(kids)} task(s), all done or abandoned: it can be completed",
                    f"{len(kids)} task(s), none open",
                    {"op": "complete_phase", "id": pid},
                )
            )
    return out


# -- the whole lint -------------------------------------------------------------------------


def lint(
    snap: Snap,
    *,
    scope: Iterable[str],
    allowed: tuple[str, ...] = C.MECHANICAL,
    band: Band | None = None,
    band_priority: Callable[[str, tuple[str, ...]], int] | None = None,
    similar: Callable[[str, str], list[str]] | None = None,
    moves: Sequence[Mapping[str, Any]] = (),
    wave_edits: Sequence[Mapping[str, Any]] = (),
    max_per_kind: int = 200,
) -> Report:
    """Every check, classified. ``scope`` is the live open work to lint; the rest of ``snap`` is
    read for graph walks. ``moves`` are the recorded renames, ``wave_edits`` the minimal tag edits
    `services.waves.plan` derived: both are INPUTS, so the engine stays pure."""
    scope = list(scope)
    items = dict(snap)  # planlint indexes a Mapping of plain dicts
    pl_band: Band = band or (lambda _i, _t: "")
    pl_prio = band_priority or (lambda _i, _t: 100)
    findings = [
        *stale_needs(snap, scope, allowed),
        *moved_globs(snap, scope, allowed, moves),
        *exact_duplicates(snap, scope, allowed),
        *wave_restamp(snap, scope, allowed, wave_edits),
    ]
    proposals = [
        *PL.overlaps(items, scope, pl_band),
        *PL.no_globs(items, scope),
        *PL.stale_refs(items, scope),
        *PL.dx_priority(items, scope, pl_band, pl_prio),
        *PL.body_refs(items, scope),
        *PL.duplicates(items, scope, similar),
    ]
    props = sorted((_proposal(p) for p in proposals), key=lambda f: (f.kind, f.ids))
    props += finished_phases(snap)
    notes: list[str] = []
    if not moves and "moved_globs" in allowed:
        notes.append("no rename record: the moved-globs class found nothing to follow")
    if similar is None:
        notes.append("duplicate hunt not run: only exact duplicates are checked")
    counts = Counter(f.kind for f in [*findings, *props])
    kept: list[C.Finding] = []
    seen: Counter[str] = Counter()
    for f in props:
        seen[f.kind] += 1
        if seen[f.kind] <= max_per_kind:
            kept.append(f)
    notes += [
        f"{kind}: {n} found, the first {max_per_kind} listed"
        for kind, n in sorted(seen.items())
        if n > max_per_kind
    ]
    ordered = sorted(findings, key=lambda f: (C.MECHANICAL.index(f.kind), f.ids))
    return Report(findings=[*ordered, *kept], items=len(scope), counts=dict(counts), notes=notes)


def lint_state(state, cfg, *, allowed: tuple[str, ...] | None = None, similar=None) -> Report:
    """`lint` over a folded `State`: builds the snapshot, derives the waves and reads the
    recorded renames. ``allowed`` narrows the mechanical classes (None: `[roadmap].mechanical_classes`)."""
    snap = S.snapshot(state)
    return lint(
        snap,
        scope=S.scope(snap),
        allowed=C.effective(cfg.roadmap.mechanical_classes if allowed is None else allowed),
        max_per_kind=cfg.roadmap.max_proposals,
        band=lambda iid, tags: PRI.kind_of(cfg, iid, tags),
        band_priority=lambda iid, tags: PRI.band(cfg, iid, tags),
        similar=similar,
        moves=list(getattr(state, "moves", [])),
        wave_edits=WV.plan(state, cfg).edits,
    )
