"""Mechanical validation of roadmap-review findings (RR-check, D-roadmap-review-modes).

A findings document comes from the deterministic lint or from an agent reviewer. `check` refuses,
by name, whatever could do harm if it were filed or applied. It is PURE: the snapshot
(`snapshot.snapshot`), the open proposal keys and the allow-list are inputs, nothing is read or
written, so a reviewer cannot make the check itself change the queue.

Problem codes (a finding with a problem is never accepted):

* ``schema``           not a finding: missing kind or ids, an unknown class or op, a malformed op;
* ``unknown_id``       an id the queue does not know;
* ``closed_id``        an id that is done or abandoned where a live one is needed;
* ``changed``          the finding describes a state that no longer holds (a stale finding);
* ``not_mechanical``   claims to be mechanical but its kind is not on the allow-list: refused as
                       mechanical, KEPT as a proposal (`downgraded`, and `accepted` as a proposal);
* ``claimed``          a mechanical change, a merge or an abandon of a claimed or branched item;
* ``fix_to_feature``   a needs edge that makes a fix or DX task wait for a feature;
* ``ineligible``       an edge to or from a task nothing may wait for (settled, decide, opted out);
* ``cycle``            an edge that, with the live graph and the edges accepted before it, closes a
                       needs cycle: the edges before it stay valid;
* ``do_not_abandon``   an abandon whose own reason says not to.

A finding that is only already known is not a problem: a proposal identical to an open one, a
repeat inside the file, or one past the per-kind cap is `dropped` with the reason.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from ...core import autoorder as AO
from ...core.graph import closure
from .. import planlint as PL
from . import classes as C

Snap = Mapping[str, Mapping[str, Any]]

#: op name -> the fields it must carry (every op also carries `id`).
OPS: dict[str, tuple[str, ...]] = {
    "needs_remove": ("dep",),
    "needs_add": ("dep",),
    "tags": (),
    "globs": ("before", "after"),
    "abandon": (),
    "priority": ("priority",),
    "complete_phase": (),
}

#: Only an IMPERATIVE not to abandon, at the start of the reason or of a clause ("Do not abandon:
#: still referenced", "Verdict: never abandon"). A reason that merely mentions the words ("no reason
#: not to abandon", "we never abandon without cause") may argue FOR abandoning: not refused.
_NOT_ABANDON = re.compile(
    r"(?:^|[.;:!]\s*|\n\s*)(?:please\s+)?(?:do\s*n[o']?t|never)\s+abandon\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class Problem:
    index: int
    key: str
    code: str
    message: str

    def as_dict(self) -> dict[str, Any]:
        return {"index": self.index, "key": self.key, "code": self.code, "message": self.message}


@dataclass
class CheckReport:
    problems: list[Problem] = field(default_factory=list)
    #: The findings that may go on: clean ones, and downgraded ones as proposals.
    accepted: list[dict[str, Any]] = field(default_factory=list)
    #: Findings refused as mechanical and kept as proposals.
    downgraded: list[dict[str, Any]] = field(default_factory=list)
    #: Findings not filed twice: {"key", "reason", "finding"}.
    dropped: list[dict[str, Any]] = field(default_factory=list)
    #: Would-be mechanical findings the lint itself skipped (claimed): passed through, never applied.
    skipped: list[dict[str, Any]] = field(default_factory=list)
    checked: int = 0

    @property
    def clean(self) -> bool:
        return not self.problems

    def as_dict(self) -> dict[str, Any]:
        return {
            "clean": self.clean,
            "checked": self.checked,
            "by_code": dict(sorted(Counter(p.code for p in self.problems).items())),
            "problems": [p.as_dict() for p in self.problems],
            "accepted": self.accepted,
            "downgraded": self.downgraded,
            "dropped": self.dropped,
            "skipped": self.skipped,
        }


def findings_of(document: Any) -> list[Any]:
    """The findings of a findings document: a list, or an object with a `findings` list (what
    `roadmap review lint --json` prints). ValueError for anything else."""
    if isinstance(document, list):
        return document
    if isinstance(document, dict) and isinstance(document.get("findings"), list):
        return document["findings"]
    raise ValueError(
        "a findings document is a JSON list of findings, or an object with a 'findings' list"
    )


def _shape(raw: Any) -> str:
    """Why ``raw`` is not a finding, or ''."""
    if not isinstance(raw, dict):
        return "a finding is an object"
    if not isinstance(raw.get("kind"), str) or not raw["kind"]:
        return "no kind"
    ids = raw.get("ids")
    if not isinstance(ids, list) or not ids or not all(isinstance(i, str) and i for i in ids):
        return "ids must be a non-empty list of item ids"
    if raw.get("class") not in C.CLASSES:
        return f"class must be one of {', '.join(C.CLASSES)}"
    op = raw.get("op")
    if op is None:
        return ""
    if not isinstance(op, dict) or op.get("op") not in OPS:
        return f"op must be an object whose 'op' is one of {', '.join(OPS)}"
    if not isinstance(op.get("id"), str) or op["id"] not in ids:
        return "op.id must be one of the finding's ids"
    missing = [k for k in OPS[op["op"]] if k not in op]
    if missing:
        return f"op {op['op']} lacks {', '.join(missing)}"
    return _field_types(op)


def _strs(value: Any) -> bool:
    return isinstance(value, list) and all(isinstance(v, str) for v in value)


def _field_types(op: dict[str, Any]) -> str:
    """Why an op's fields are of the wrong type, or ''. The file is written by an agent: a list
    where an id belongs must be a schema problem, not a crash further down."""
    for name in ("dep", "repoint_to"):
        if name in op and not isinstance(op[name], str):
            return f"op {op['op']}: {name} must be an item id"
    for name in ("before", "after", "add_tags", "remove_tags"):
        if name in op and not _strs(op[name]):
            return f"op {op['op']}: {name} must be a list of strings"
    if "priority" in op and (
        isinstance(op["priority"], bool) or not isinstance(op["priority"], int)
    ):
        return f"op {op['op']}: priority must be an integer"
    return ""


def _live(snap: Snap, iid: str) -> bool:
    return iid in snap and not snap[iid]["terminal"]


class _Ctx:
    def __init__(self, snap: Snap, band: Callable[[str, tuple[str, ...]], str] | None) -> None:
        self.snap = snap
        self.band = band or (lambda _i, _t: "")
        self.needs: dict[str, list[str]] = {i: list(d["needs"]) for i, d in snap.items()}

    def cand(self, iid: str) -> AO.Cand | None:
        d = self.snap.get(iid)
        if d is None:
            return None
        return AO.Cand(
            iid,
            bool(d["terminal"]),
            str(d["kind"]),
            tuple(str(t) for t in d["tags"]),
            tuple(self.needs.get(iid, ())),
        )

    def reaches(self, start: str, target: str) -> bool:
        return target in closure(start, lambda n: self.needs.get(n, []))

    def kind(self, iid: str) -> str:
        return self.band(iid, tuple(str(t) for t in self.snap[iid]["tags"]))


def _ids_problem(
    ctx: _Ctx, op: dict[str, Any] | None, ids: Sequence[str], cls: str
) -> tuple[str, str] | None:
    snap = ctx.snap
    # a stale-need removal names the settled or missing item it drops: that id may be gone
    exempt = {op["dep"]} if op is not None and op["op"] == "needs_remove" else set()
    unknown = [i for i in ids if i not in snap and i not in exempt]
    if unknown:
        return "unknown_id", f"no such item: {', '.join(unknown)}"
    if op is None:
        return None
    kind = op["op"]
    targets = [op["id"]]
    if kind in ("needs_add",):
        targets.append(op["dep"])
    if kind == "abandon" and op.get("repoint_to"):
        targets.append(op["repoint_to"])
    for t in targets:
        if t not in snap:
            return "unknown_id", f"no such item: {t}"
        if snap[t]["terminal"] and not (kind == "complete_phase"):
            return "closed_id", f"{t} is {snap[t]['state']}: only a live item can be changed"
    return _stale_problem(snap, op, cls)


def _stale_problem(snap: Snap, op: dict[str, Any], cls: str) -> tuple[str, str] | None:
    """The finding describes a state that no longer holds."""
    kind, iid = op["op"], op["id"]
    if kind == "needs_remove":
        dep = op["dep"]
        if dep not in snap[iid]["needs"]:
            return "changed", f"{iid} no longer needs {dep}"
        if cls == C.CLS_MECHANICAL and dep in snap and not snap[dep]["terminal"]:
            return "changed", f"{dep} is still open: the need is not stale"
    if kind == "globs" and list(op["before"]) != list(snap[iid]["globs"]):
        return "changed", f"{iid}'s globs are no longer {op['before']}"
    return None


def _claimed(ctx: _Ctx, op: dict[str, Any] | None, cls: str) -> str | None:
    if op is None:
        return None
    names = [op["id"], op.get("dep") if op["op"] == "needs_add" else None, op.get("repoint_to")]
    held = [n for n in names if n and ctx.snap[n].get("claimed")]
    if not held:
        return None
    if cls == C.CLS_MECHANICAL or op["op"] in ("abandon",):
        return f"{', '.join(held)} is claimed or has a branch: never changed, merged or abandoned mechanically"
    return None


def _edge_problem(ctx: _Ctx, op: dict[str, Any]) -> tuple[str, str] | None:
    later, earlier = op["id"], op["dep"]
    if later == earlier:
        return "schema", "an item cannot need itself"
    if ctx.reaches(later, earlier):
        return "changed", f"{later} already waits for {earlier}"
    bad = AO.eligible(ctx.cand(later)) or AO.eligible(ctx.cand(earlier))
    if bad:
        return "ineligible", f"{later}/{earlier}: {bad}"
    if ctx.kind(later) in PL.FIXABLE_KINDS and ctx.kind(earlier) not in PL.FIXABLE_KINDS:
        return (
            "fix_to_feature",
            f"{later} is a fix/DX task: it never waits for the feature {earlier}",
        )
    if ctx.reaches(earlier, later):
        return "cycle", f"{later} needs {earlier}, which already (transitively) needs {later}"
    return None


def check(
    findings: Sequence[Any],
    snap: Snap,
    *,
    allowed: tuple[str, ...] = C.MECHANICAL,
    band: Callable[[str, tuple[str, ...]], str] | None = None,
    open_keys: Iterable[str] = (),
    max_per_kind: int | None = None,
) -> CheckReport:
    """Validate ``findings`` against the queue ``snap``. Edges are taken IN ORDER: each accepted
    ``needs_add`` joins the graph the next one is checked against, so a cycle is reported at the
    edge that closes it and the ones before it stay valid."""
    rep = CheckReport(checked=len(findings))
    ctx = _Ctx(snap, band)
    already = set(open_keys)
    per_kind: Counter[str] = Counter()
    for index, raw in enumerate(findings):
        why = _shape(raw)
        if why:
            rep.problems.append(Problem(index, "", "schema", why))
            continue
        kind, ids, op, cls = raw["kind"], raw["ids"], raw.get("op"), raw["class"]
        key = C.key_of(kind, ids, op)
        if cls == C.CLS_PROPOSAL and key in already:  # known before it is judged again
            rep.dropped.append(
                {"key": key, "reason": "already an open proposal", "finding": {**raw, "key": key}}
            )
            continue
        found = _verdict(ctx, rep, index, key, raw, allowed)
        if found is None:
            continue
        problem, cls = found
        if problem is not None:
            rep.problems.append(Problem(index, key, *problem))
            if problem[0] != "not_mechanical":
                continue
        out = {**raw, "class": cls, "key": key}
        if cls == C.CLS_SKIPPED:
            rep.skipped.append(out)
            continue
        if cls == C.CLS_PROPOSAL:
            if key in already:
                rep.dropped.append(
                    {"key": key, "reason": "already an open proposal", "finding": out}
                )
                continue
            if max_per_kind is not None and per_kind[kind] >= max_per_kind:
                rep.dropped.append(
                    {
                        "key": key,
                        "reason": f"over the per-kind cap of {max_per_kind}",
                        "finding": out,
                    }
                )
                continue
            per_kind[kind] += 1
            already.add(key)
        if op is not None and op["op"] == "needs_add":
            ctx.needs.setdefault(op["id"], []).append(op["dep"])
        rep.accepted.append(out)
    return rep


def _verdict(
    ctx: _Ctx, rep: CheckReport, index: int, key: str, raw: dict[str, Any], allowed: tuple[str, ...]
) -> tuple[tuple[str, str] | None, str] | None:
    """``(problem or None, the class the finding goes on as)``, or None for a problem already
    recorded as terminal."""
    kind, ids, op, cls = raw["kind"], raw["ids"], raw.get("op"), raw["class"]
    if cls == C.CLS_SKIPPED:
        return (
            (None, cls)
            if all(i in ctx.snap for i in ids)
            else (("unknown_id", "no such item"), cls)
        )
    bad = _ids_problem(ctx, op, ids, cls)
    if bad:
        return bad, cls
    held = _claimed(ctx, op, cls)
    if held:
        return ("claimed", held), cls
    downgrade = None
    if cls == C.CLS_MECHANICAL and not (kind in C.MECHANICAL and kind in allowed):
        downgrade = (
            "not_mechanical",
            f"{kind!r} is not on the mechanical allow-list in force: kept as a proposal only",
        )
        rep.downgraded.append({**raw, "class": C.CLS_PROPOSAL, "key": key})
        cls = C.CLS_PROPOSAL
    if op is not None:
        if op["op"] == "needs_add":
            bad = _edge_problem(ctx, op)
            if bad:
                return bad, cls
        if op["op"] == "abandon" and any(
            _NOT_ABANDON.search(str(raw.get(f, ""))) for f in ("detail", "evidence", "reason")
        ):
            return ("do_not_abandon", "the finding's own reason says not to abandon"), cls
    return downgrade, cls
