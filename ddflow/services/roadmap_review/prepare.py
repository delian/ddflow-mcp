"""Preparing a roadmap review run for READ-ONLY reviewer agents (RR-prepare, D-roadmap-review-modes).

PURE: plain dicts go in, a ``{relative path: text}`` bundle comes out; the caller writes it. The
bundle is what a reviewer lane needs and nothing it could change the queue with:

* ``domains/<d>.json``   one slice of the open work (phases, tasks with bodies, the state of every
                         item they need that lies outside the slice);
* ``decisions.json``     the live decisions and the rules, for contradictions between them;
* ``bugs.json``          the open bugs, for obsolete and duplicate ones;
* ``index.json``         every open item as ``[id, phase, title]``, so a duplicate in another slice
                         can be found by name;
* ``briefs/<d>.md``      the reviewer instructions for that slice (the shipped template);
* ``manifest.json``      the run: what was split how, the queue digest it was made from, the limits;
* ``findings/``          the ONLY place a reviewer writes: ``findings/<d>.json``, a list of findings
                         in the shape `services.roadmap_review.check` validates.

The split is bounded: a slice holds at most ``tasks_per_domain`` open tasks (a phase larger than that
is cut into chunks), every body is cut at ``body_max_chars`` (and says so), and a reviewer may file at
most ``max_findings`` per slice. The mirror of the manual review of 2026-10-17 and 2026-11-21: one
reviewer per slice, one for the decisions, one for the bugs.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

BY = ("phase", "all")
#: The kinds of slice, in manifest order.
KINDS = ("tasks", "decisions", "bugs")
FINDINGS_DIR = "findings"

Snap = Mapping[str, Mapping[str, Any]]


@dataclass
class Domain:
    name: str
    kind: str
    #: The phases the slice covers (a chunk of a big phase names it too).
    phases: list[str] = field(default_factory=list)
    #: The ids of the records in the slice (open tasks, open bugs, or '' for decisions).
    ids: list[str] = field(default_factory=list)
    #: True when the slice is a chunk of a phase too large for one reviewer.
    chunk: bool = False

    def entry(self) -> dict[str, Any]:
        return {
            "domain": self.name,
            "kind": self.kind,
            "phases": self.phases,
            "records": len(self.ids),
            "chunk": self.chunk,
            "data": f"domains/{self.name}.json" if self.kind == "tasks" else f"{self.kind}.json",
            "brief": f"briefs/{self.name}.md",
            "findings": f"{FINDINGS_DIR}/{self.name}.json",
        }


def _cut(text: Any, limit: int) -> tuple[str, bool]:
    """``text`` cut at ``limit`` characters (0 = no cut) and whether it was cut."""
    s = str(text or "")
    return (s, False) if not limit or len(s) <= limit else (s[:limit], True)


def _chunks(seq: Sequence[str], size: int) -> list[list[str]]:
    size = max(1, size)
    return [list(seq[i : i + size]) for i in range(0, len(seq), size)]


def open_tasks_by_phase(snap: Snap) -> dict[str, list[str]]:
    """Open work items (not phases, not settled) by their phase ('' for none), each list in id
    order, the phases in the order of their creation (then id): the oldest phases come first."""
    phases = {i: d for i, d in snap.items() if d["kind"] == "phase" and not d["terminal"]}
    order = sorted(phases, key=lambda p: (phases[p].get("created_at") or "~", p))
    by: dict[str, list[str]] = {p: [] for p in order}
    by[""] = []
    for iid in sorted(snap):
        d = snap[iid]
        if d["kind"] == "phase" or d["terminal"]:
            continue
        by.setdefault(d.get("parent", "") if d.get("parent", "") in by else "", []).append(iid)
    return {p: ids for p, ids in by.items() if ids}


def split_tasks(snap: Snap, *, by: str, per_domain: int, phase: str = "") -> list[Domain]:
    """The slices of the open tasks. ``by`` is ``phase`` (consecutive phases are packed together
    until a slice would pass ``per_domain`` tasks; a bigger phase is cut into chunks) or ``all``
    (every open task in id order, cut into chunks of ``per_domain``). ``phase`` names ONE phase: only
    its tasks are sliced (a phase review), chunked at ``per_domain``."""
    groups = open_tasks_by_phase(snap)
    if phase:
        groups = {phase: groups.get(phase, [])} if groups.get(phase) else {}
    if by == "all" and not phase:
        everything = [t for ids in groups.values() for t in ids]
        pieces = [([], c) for c in _chunks(sorted(everything), per_domain)]
        domains = [
            Domain("", "tasks", _phases_of(snap, c), c, chunk=len(pieces) > 1) for _, c in pieces
        ]
    else:
        domains = _pack(snap, groups, per_domain)
    for n, d in enumerate(domains, 1):
        d.name = f"d{n:02d}"
    return domains


def _phases_of(snap: Snap, ids: Iterable[str]) -> list[str]:
    return sorted({snap[i].get("parent", "") for i in ids if snap[i].get("parent", "")})


def _pack(snap: Snap, groups: Mapping[str, list[str]], per_domain: int) -> list[Domain]:
    out: list[Domain] = []
    cur = Domain("", "tasks")
    for phase, ids in groups.items():
        if len(ids) > per_domain:
            if cur.ids:
                out.append(cur)
                cur = Domain("", "tasks")
            out += [
                Domain("", "tasks", [phase] if phase else [], c, chunk=True)
                for c in _chunks(ids, per_domain)
            ]
            continue
        if cur.ids and len(cur.ids) + len(ids) > per_domain:
            out.append(cur)
            cur = Domain("", "tasks")
        cur.ids += ids
        if phase:
            cur.phases.append(phase)
    if cur.ids:
        out.append(cur)
    return out


def task_doc(snap: Snap, domain: Domain, *, body_max: int, run: str) -> dict[str, Any]:
    """The JSON a reviewer reads for one slice."""
    inside = set(domain.ids)
    tasks, cut = [], 0
    outside: set[str] = set()
    for iid in domain.ids:
        d = snap[iid]
        body, was_cut = _cut(d["body"], body_max)
        cut += was_cut
        tasks.append(
            {
                "id": iid,
                "phase": d.get("parent", ""),
                "kind": d["kind"],
                "title": d["title"],
                "state": d["state"],
                "priority": d["priority"],
                "needs": d["needs"],
                "globs": d["globs"],
                "tags": d["tags"],
                "claimed": d["claimed"],
                "created_at": d.get("created_at", ""),
                "body": body,
                **({"body_cut_at": body_max} if was_cut else {}),
            }
        )
        outside |= {n for n in d["needs"] if n not in inside}
    phases = []
    for pid in domain.phases:
        d = snap.get(pid)
        if d is None:
            continue
        body, was_cut = _cut(d["body"], body_max)
        phases.append(
            {
                "id": pid,
                "title": d["title"],
                "state": d["state"],
                "needs": d["needs"],
                "tags": d["tags"],
                "created_at": d.get("created_at", ""),
                "body": body,
                **({"body_cut_at": body_max} if was_cut else {}),
            }
        )
        cut += was_cut
    refs = {
        n: {
            "state": snap[n]["state"],
            "title": snap[n]["title"][:120],
            "phase": snap[n].get("parent", ""),
        }
        if n in snap
        else {"state": "missing"}
        for n in sorted(outside)
    }
    return {
        "run": run,
        "domain": domain.name,
        "kind": "tasks",
        "chunk_of_a_phase": domain.chunk,
        "phases": phases,
        "tasks": tasks,
        "needs_outside_this_domain": refs,
        "bodies_cut": cut,
    }


def index_doc(snap: Snap) -> list[list[str]]:
    """Every open work item as ``[id, phase, title]``: how a reviewer finds a twin elsewhere."""
    return [
        [i, d.get("parent", ""), d["title"][:100]]
        for i, d in sorted(snap.items())
        if not d["terminal"] and d["kind"] != "phase"
    ]


def decisions_doc(
    decisions: Sequence[Mapping[str, Any]],
    rules: Sequence[Mapping[str, Any]],
    *,
    run: str,
    body_max: int,
) -> dict[str, Any]:
    """The live decisions and the rules with their text cut at ``body_max``."""

    def row(r: Mapping[str, Any]) -> dict[str, Any]:
        text, was_cut = _cut(r.get("text", ""), body_max)
        return {
            **{k: v for k, v in r.items() if k != "text"},
            "text": text,
            **({"text_cut_at": body_max} if was_cut else {}),
        }

    return {
        "run": run,
        "domain": "decisions",
        "kind": "decisions",
        "decisions": [row(r) for r in decisions],
        "rules": [row(r) for r in rules],
    }


def bugs_doc(bugs: Sequence[Mapping[str, Any]], *, run: str, body_max: int) -> dict[str, Any]:
    rows = []
    for b in bugs:
        text, was_cut = _cut(b.get("summary", ""), body_max)
        rows.append(
            {
                **{k: v for k, v in b.items() if k != "summary"},
                "summary": text,
                **({"summary_cut_at": body_max} if was_cut else {}),
            }
        )
    return {"run": run, "domain": "bugs", "kind": "bugs", "bugs": rows}


def brief_vars(domain: Domain, *, run: str, max_findings: int, body_max: int) -> dict[str, str]:
    """The variables of the reviewer template for one slice (text only: the stdlib renderer and
    Jinja agree on `{{ name }}`)."""
    e = domain.entry()
    return {
        "run": run,
        "domain": domain.name,
        "kind": domain.kind,
        "records": str(len(domain.ids)),
        "phases": ", ".join(domain.phases) or "(none)",
        "data_file": e["data"],
        "findings_file": e["findings"],
        "max_findings": str(max_findings),
        "body_max_chars": str(body_max) if body_max else "no cut",
        "scope_text": SCOPE_TEXT[domain.kind],
    }


#: What a slice asks of its reviewer, by kind (the rest of the instructions is the template).
SCOPE_TEXT = {
    "tasks": (
        "Review every phase and open task in your data file: intent of the phase, then each task "
        "(already done on main, superseded, duplicate, to combine, wrong or missing needs, stale "
        "globs, wrong phase, stale or thin description) and the gaps the phase's goal still has. "
        "`needs_outside_this_domain` gives the state of what your tasks wait for; `index.json` lets "
        "you look for a twin in another slice."
    ),
    "decisions": (
        "Review the decisions and the rules for CONTRADICTIONS (two that disagree about the same "
        "thing, a rule a decision made obsolete, a rule nobody can follow), for decisions that "
        "were superseded in effect without being recorded so, and for a rule with no check."
    ),
    "bugs": (
        "Review every open bug: already fixed on main (cite the commit), invalid, a duplicate of "
        "another bug or of a task, mis-scoped, or missing the regression-test hint its fix needs."
    ),
}


def manifest_doc(
    run: str,
    *,
    by: str,
    digest: str,
    domains: Sequence[Domain],
    limits: Mapping[str, Any],
    phase: str = "",
) -> dict[str, Any]:
    return {
        "run": run,
        "phase": phase,
        "schema": "roadmap-review-run@1",
        "domain_by": by,
        "queue_digest": digest,
        "limits": dict(limits),
        "domains": [d.entry() for d in domains],
        "rules": [
            "reviewers are read-only: they write only their findings file",
            "every finding is a PROPOSAL: class is never `mechanical`",
            "findings are validated by `ddflow roadmap review check <findings file>`",
        ],
    }


def dumps(doc: Any) -> str:
    return json.dumps(doc, indent=1, sort_keys=True, ensure_ascii=False) + "\n"
