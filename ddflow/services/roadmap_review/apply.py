"""Turning findings into ONE batch of item edits, and a run's evidence back into its undo
(RR-apply, D-roadmap-review-modes).

PURE: a snapshot (`snapshot.snapshot`) and findings go in, batch entries and the evidence come out;
nothing is read or written here, so the planning can be tested without a repository and the caller
decides what happens under the lock.

``plan_ops`` replays the findings' ops IN ORDER on a working copy of each item's needs, globs, tags
and priority, then emits one entry per CHANGED item (the batch refuses two entries for one id) and
one abandon per duplicate. Replaying on a working copy is what lets two findings touch one item (a
stale need and a re-pointed need on the same dependent) without one overwriting the other, and what
lets the cycle test see the edges already planned. A finding that cannot be applied after the
earlier ones is SKIPPED with the reason, never forced: the rest of the run goes on.

``rollback_plan`` is the inverse: from a run's recorded ``before`` it builds the entries that put
every field back, refusing when an item is no longer as the run left it (its digest differs).
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from ...core.graph import closure
from . import classes as C
from . import snapshot as S

Snap = Mapping[str, Mapping[str, Any]]
#: The item fields an op may change, in the order an entry carries them.
FIELDS = ("needs", "globs", "tags", "priority")


@dataclass
class Plan:
    #: Batch entries: ``{"id", <field>: <new value>, ...}`` for each changed item.
    entries: list[dict[str, Any]] = field(default_factory=list)
    #: id -> reason, for the batch's abandon.
    abandon: dict[str, str] = field(default_factory=dict)
    #: What changed, for the evidence: ``{"id", "keys", "before", "after"}`` per item.
    changes: list[dict[str, Any]] = field(default_factory=list)
    #: ``{"id", "into", "key", "before"}`` per abandoned duplicate.
    abandoned: list[dict[str, Any]] = field(default_factory=list)
    #: Findings that could not be applied after the earlier ones: ``{"key", "kind", "why"}``.
    skipped: list[dict[str, str]] = field(default_factory=list)
    #: Findings that were applied: their keys.
    applied: list[str] = field(default_factory=list)
    #: Every id the plan reads or writes (the items whose digest the lock re-checks).
    touched: list[str] = field(default_factory=list)

    @property
    def empty(self) -> bool:
        return not self.entries and not self.abandon


class Changed(Exception):
    """Raised under the lock when the queue is no longer the one the plan was made from."""


def _work(snap: Snap) -> dict[str, dict[str, Any]]:
    return {
        i: {k: (list(d[k]) if isinstance(d[k], list) else d[k]) for k in FIELDS}
        for i, d in snap.items()
    }


def _reaches(work: Mapping[str, Mapping[str, Any]], start: str, target: str) -> bool:
    return target in closure(start, lambda n: work.get(n, {}).get("needs", []))


def _dependents(snap: Snap, work: Mapping[str, Mapping[str, Any]], dep: str) -> list[str]:
    return sorted(i for i, d in snap.items() if not d["terminal"] and dep in work[i]["needs"])


def _op_problem(snap: Snap, work: dict[str, dict[str, Any]], op: Mapping[str, Any]) -> str:
    """Why ``op`` cannot be applied to ``work``, or '' (and it is applied)."""
    kind, iid = op["op"], op["id"]
    w = work[iid]
    if kind == "needs_remove":
        if op["dep"] not in w["needs"]:
            return f"{iid} no longer needs {op['dep']}"
        w["needs"].remove(op["dep"])
    elif kind == "needs_add":
        dep = op["dep"]
        if dep in w["needs"]:
            return f"{iid} already needs {dep}"
        if iid == dep or _reaches(work, dep, iid):
            return f"{iid} needs {dep} would close a dependency cycle"
        w["needs"].append(dep)
    elif kind == "globs":
        if list(op["before"]) != w["globs"]:
            return f"{iid}'s globs are no longer {list(op['before'])}"
        w["globs"] = list(op["after"])
    elif kind == "tags":
        w["tags"] = [t for t in w["tags"] if t not in op.get("remove_tags", [])]
        w["tags"] += [t for t in op.get("add_tags", []) if t not in w["tags"]]
    elif kind == "priority":
        w["priority"] = int(op["priority"])
    elif kind == "abandon":
        return _abandon_problem(snap, work, op)
    else:
        return (
            "completing a phase is its own gated act: `ddflow phase complete`"
            if kind == "complete_phase"
            else f"no way to apply {kind!r}"
        )
    return ""


def _abandon_blocker(snap: Snap, dup: str) -> str:
    if snap[dup].get("claimed"):
        return f"{dup} is claimed or has a branch: never abandoned here"
    kids = sorted(i for i, d in snap.items() if d.get("parent") == dup and not d["terminal"])
    if kids:  # an umbrella's wave comes from its children: re-pointing would move waves
        return f"{dup} has open children ({', '.join(kids)}): not abandoned here"
    return ""


def _abandon_problem(snap: Snap, work: dict[str, dict[str, Any]], op: Mapping[str, Any]) -> str:
    """Re-point the dependents of the abandoned item (``repoint_to``) on ``work``, or say why that
    is not possible: a dependent that is someone's work is never edited here, and a re-point that
    would close a cycle is refused."""
    dup, keep = op["id"], op.get("repoint_to") or ""
    if why := _abandon_blocker(snap, dup):
        return why
    deps = _dependents(snap, work, dup)
    if not keep:
        # an abandon that strands its dependents is the operator's call (`ddflow abandon`), not a plan's
        return f"{', '.join(deps)} still need {dup}: re-point them first" if deps else ""
    held = [d for d in deps if snap[d].get("claimed") and d != dup]
    if held:
        return f"{', '.join(held)} needs {dup} and is claimed or has a branch: not re-pointed"
    for d in deps:
        if d != keep and _reaches(work, keep, d):
            return f"re-pointing {d} to {keep} would close a dependency cycle"
    for d in deps:
        moved = [keep if n == dup else n for n in work[d]["needs"]]
        work[d]["needs"] = [n for n in dict.fromkeys(moved) if n != d]
    return ""


def _diff(snap: Snap, work: Mapping[str, Mapping[str, Any]], iid: str) -> tuple[dict, dict]:
    before, after = {}, {}
    for k in FIELDS:
        if work[iid][k] != snap[iid][k]:
            before[k], after[k] = snap[iid][k], work[iid][k]
    return before, after


def _copy(work: Mapping[str, Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
    return {
        i: {k: (list(v) if isinstance(v, list) else v) for k, v in w.items()}
        for i, w in work.items()
    }


def _replay(
    findings: Iterable[Mapping[str, Any]], snap: Snap, plan: Plan, reason: Callable[[str, str], str]
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]], dict[str, list[str]]]:
    """Replay the findings' ops on a working copy: ``(work, gone, who)`` -- the new values, the
    abandoned duplicates, and which finding keys changed each item. Fills ``plan.applied`` and
    ``plan.skipped``."""
    work = _work(snap)
    who: dict[str, list[str]] = {}
    gone: dict[str, dict[str, Any]] = {}
    survivors: set[str] = set()
    for f in findings:
        op, key, kind = f.get("op"), f["key"], f["kind"]
        why = _skip_reason(op, gone, survivors, snap, trial := _copy(work))
        if why:
            plan.skipped.append({"key": key, "kind": kind, "why": why})
            continue
        prior, work = work, trial
        plan.applied.append(key)
        iid = op["id"]
        if op["op"] != "abandon":
            who.setdefault(iid, []).append(key)
            continue
        keep = op.get("repoint_to") or ""
        survivors.add(keep)
        gone[iid] = {"id": iid, "into": keep, "key": key, "before": {"state": snap[iid]["state"]}}
        plan.abandon[iid] = reason(iid, keep)
        for d in _dependents(snap, prior, iid):
            who.setdefault(d, []).append(key)  # a re-pointed dependent changes because of this key
    return work, gone, who


def _skip_reason(op, gone, survivors, snap: Snap, trial: dict[str, dict[str, Any]]) -> str:
    """Why a finding is skipped (applying it to ``trial`` otherwise), or ''. Chains of duplicates
    (C into A, A into B) take one link per run: the dependents of C were pointed at A, so A must
    still stand when the run ends."""
    if not op:
        return "it carries no change to apply"
    if op["id"] in gone:
        return f"{op['id']} is abandoned as a duplicate in this run"
    if op["id"] in survivors:
        return f"{op['id']} is the survivor of a duplicate abandoned in this run: next run"
    if op.get("repoint_to") in gone:
        return f"{op['repoint_to']} is abandoned as a duplicate in this run: next run"
    return _op_problem(snap, trial, op)


def plan_ops(
    findings: Iterable[Mapping[str, Any]],
    snap: Snap,
    *,
    abandon_reason: Callable[[str, str], str] = lambda dup, keep: f"duplicate of {keep}",
) -> Plan:
    """The plan for ``findings`` (dicts with ``key``, ``kind`` and an ``op``), applied in the order
    given: a finding that cannot be applied after the ones before it is skipped, with its reason."""
    plan = Plan()
    work, gone, who = _replay(findings, snap, plan, abandon_reason)
    for iid in sorted(i for i in work if i not in gone):
        before, after = _diff(snap, work, iid)
        if not after:
            continue
        entry: dict[str, Any] = {"id": iid, **after}
        if "needs" in after:
            entry["allow_unknown_needs"] = True  # only ever REMOVES an unknown id, never adds one
        plan.entries.append(entry)
        plan.changes.append(
            {"id": iid, "keys": sorted(set(who.get(iid, []))), "before": before, "after": after}
        )
    plan.abandoned = [gone[i] for i in sorted(gone)]
    plan.touched = sorted(
        {e["id"] for e in plan.entries}
        | set(gone)
        | {g["into"] for g in gone.values() if g["into"]}
    )
    return plan


def after_digest(item: Mapping[str, Any], fields: Mapping[str, Any]) -> str:
    """The digest of ``item`` once ``fields`` are applied to it (what a rollback must still find)."""
    return S.digest({**item, **{k: v for k, v in fields.items() if k in FIELDS}})


def abandoned_digest(item: Mapping[str, Any]) -> str:
    return S.digest({**item, "state": "abandoned"})


def evidence(plan: Plan, snap: Snap) -> dict[str, Any]:
    """The run's audit record: enough to undo it. Every change carries ``after_digest``."""
    return {
        "applied": [
            {**c, "after_digest": after_digest(snap[c["id"]], c["after"])} for c in plan.changes
        ],
        "abandoned": [
            {**a, "after_digest": abandoned_digest(snap[a["id"]])} for a in plan.abandoned
        ],
        "skipped": plan.skipped,
    }


# -- rollback ---------------------------------------------------------------------------------


@dataclass
class Rollback:
    entries: list[dict[str, Any]] = field(default_factory=list)
    reopen: list[str] = field(default_factory=list)
    #: Items the run changed that are no longer as it left them: the rollback is refused.
    changed: list[str] = field(default_factory=list)


def rollback_plan(recorded: Mapping[str, Any], snap: Snap) -> Rollback:
    """The entries that restore every item ``recorded`` (a run's evidence) changed, and the
    abandoned duplicates to reopen. ``changed`` names an item that is not as the run left it."""
    out = Rollback()
    for c in recorded.get("applied", []):
        d = snap.get(c["id"])
        if d is None or S.digest(d) != c["after_digest"]:
            out.changed.append(c["id"])
            continue
        entry: dict[str, Any] = {"id": c["id"], **c["before"]}
        if "needs" in c["before"]:
            entry["allow_unknown_needs"] = True  # the restored list names the ids that were gone
        out.entries.append(entry)
    for a in recorded.get("abandoned", []):
        d = snap.get(a["id"])
        if d is None or S.digest(d) != a["after_digest"] or d["state"] != "abandoned":
            out.changed.append(a["id"])
            continue
        out.reopen.append(a["id"])
    return out


def op_of(kind: str, ids: Sequence[str], op: Mapping[str, Any] | None) -> dict[str, Any]:
    """A finding dict for ``plan_ops`` from the parts of a proposal."""
    return {"key": C.key_of(kind, ids, dict(op) if op else None), "kind": kind, "op": op}
