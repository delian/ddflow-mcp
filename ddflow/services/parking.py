"""Park instead of drop (DX-park-record): a lane that loses its lease with work attached
keeps that work and is restored when what it waited on clears.

Every way a lease ends with a worktree behind it -- a break for a waiter, an expiry, a forced
release, a person's `lanes park` -- records a `lane.parked`: the item, the branch and worktree
(the lease already keeps them), the gates passed, the REASON and the RESTORE CONDITION (an item
that must merge, files that must be free, a time, or an operator). Nothing here stores more
than the log holds: whether a park may be restored NOW, and the resume brief, are derived from
the log and the tree each time they are asked for.

* `standing`: parked, RESUME-READY, reclaimed (someone holds the item) or moot (it finished).
* `queue`: the open parks, resume-ready first, then oldest first.
* `brief`: the unfinished gates in order, the work attached and the exact next commands; every
  recorded text is fenced as data.
* `park` / `resume` / `discard`: the three writes. A resume is recorded by the claim that takes
  the item back (`note_reclaimed`); a discard needs a stated reason.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Any

from ..config import Config
from ..core import clock
from ..core import provenance as P
from ..core.admission import conflicts, shared_globs
from ..core.handlers.parking import DISCARDED, PARKED, RESUMED, parked_of
from ..core.records import Item, Lease, State
from ..core.textcut import clip
from ..infra import worktree as W
from .gates.defs import pipeline_for
from .lanes.safe import safe

ITEM, GLOB, TIME, OPERATOR, FREE = "item", "glob", "time", "operator", "free"
KINDS = (ITEM, GLOB, TIME, OPERATOR, FREE)
CAUSES = ("break", "expiry", "forced", "person")

#: Standings of an open park.
WAITING, READY, RECLAIMED, MOOT = "parked", "resume-ready", "reclaimed", "moot"

#: Most commits and paths a record or a brief names; the rest is a count.
MAX_LISTED = 12
#: Gate outcomes that settle a gate: it is not redone on a resume.
SETTLED = ("passed", "skipped")


class ParkError(ValueError):
    """A park act refused: nothing parked there, no reason given, an unknown condition."""


@dataclass(frozen=True)
class Restore:
    """What restores a parked lane: ``kind`` plus the ``target`` item or glob, or the ``at``
    time (ISO), whichever the kind uses."""

    kind: str = FREE
    target: str = ""
    at: str = ""

    def checked(self) -> Restore:
        if self.kind not in KINDS:
            raise ParkError(f"unknown restore condition {self.kind!r}: one of {', '.join(KINDS)}")
        if self.kind in (ITEM, GLOB) and not self.target and self.kind == ITEM:
            raise ParkError("a restore condition on an item names that item")
        if self.kind == TIME and not clock.epoch(self.at):
            raise ParkError("a restore condition on a time names an ISO time")
        return self

    def as_dict(self) -> dict[str, str]:
        return {"kind": self.kind, "target": self.target, "at": self.at}

    def text(self) -> str:
        return {
            ITEM: f"{safe(self.target)} is merged or finished",
            GLOB: f"{safe(self.target) or 'its files'} are free of other leases",
            TIME: f"{safe(self.at)} has passed",
            OPERATOR: "an operator resumes it",
            FREE: "nothing blocks it",
        }.get(self.kind, "unknown")


@dataclass(frozen=True)
class Standing:
    state: str
    why: str

    @property
    def ready(self) -> bool:
        return self.state == READY


def _passed(it: Item) -> list[str]:
    return [g for g, rec in it.gates.items() if rec.outcome == "passed"]


def _capped(rows: Iterable[str]) -> list[str]:
    """At most MAX_LISTED rows, the rest said as a count so a reader never takes a cut list
    for the whole."""
    rows = list(rows)
    out = [str(r)[:200] for r in rows[:MAX_LISTED]]
    if len(rows) > MAX_LISTED:
        out.append(f"(+{len(rows) - MAX_LISTED} more)")
    return out


def park_lease(
    log,
    it: Item,
    lease: Lease,
    *,
    cause: str,
    reason: str,
    restore: Restore,
    tree: dict[str, Any] | None = None,
) -> Any:
    """Record that ``lease`` on ``it`` ended with its work attached. Nothing is recorded for a
    lease with no worktree (no work is attached) or an item that is finished. Returns the
    event, or None. Reads no git: callers hold the log's lock (a ``tree`` measured earlier may
    be handed in)."""
    if it.terminal or not lease.worktree:
        return None
    tree = tree or {}
    return log.append(
        "lane.parked",
        it.id,
        {
            "holder": lease.holder,
            "branch": lease.branch or it.branch,
            "worktree": lease.worktree,
            "reason": reason[:500],
            "cause": cause,
            "restore": restore.checked().as_dict(),
            "gates": _passed(it),
            "commits": _capped(tree.get("commits", ())),
            "dirty": _capped(tree.get("dirty", ())),
        },
    )


def measure(repo, stored: str, base: str = "") -> dict[str, Any]:
    """Read a parked worktree: the commits it has beyond ``base``, the paths it changed and
    not committed, and the commit count (-1 when git could not tell). Reads git: never call it
    under the log's lock. An absent tree answers ``{}``."""
    if not stored:
        return {}
    path = W.load_path(repo, stored)
    if not path.is_dir():
        return {}
    base = base or W.default_branch(repo)
    tw = W.tree_work(path, base)
    out: dict[str, Any] = {"ahead": tw.ahead, "dirty": tw.work if tw.readable else []}
    r = W.git(path, "log", "--oneline", f"-{MAX_LISTED}", f"{base}..HEAD")
    out["commits"] = r.out.splitlines() if r.ok else []
    return out


def enabled(cfg: Config) -> bool:
    return bool(cfg.lanes.park)


def _open(st: State, item_id: str) -> dict[str, Any] | None:
    row = parked_of(st).get(item_id)
    return row if row is not None and row["state"] == PARKED else None


def open_parks(st: State) -> list[dict[str, Any]]:
    """Every park not yet resumed or discarded, oldest first."""
    rows = [r for r in parked_of(st).values() if r["state"] == PARKED]
    return sorted(rows, key=lambda r: (r["at"], r["item"]))


def standing(st: State, cfg: Config, row: dict[str, Any], now: float) -> Standing:
    """Whether ``row`` may be restored now. Pure: the log's state and a clock."""
    it = st.items.get(row["item"])
    if it is None or it.removed or it.terminal:
        return Standing(MOOT, "the item is finished or gone")
    grace = cfg.lease.grace_s
    if it.lease is not None and it.lease.live(now, grace):
        return Standing(RECLAIMED, f"held by {safe(it.lease.holder)}")
    r = row["restore"]
    kind, target = r["kind"], r["target"]
    if kind == ITEM:
        t = st.items.get(target)
        if t is None or t.removed:
            return Standing(READY, f"{safe(target)} is gone")
        if t.terminal or t.merged_sha:
            return Standing(READY, f"{safe(target)} has merged")
        return Standing(WAITING, f"waits for {safe(target)} to merge")
    if kind == GLOB:
        want = [target] if target else list(it.globs)
        for other, lease in st.active_leases(now, grace).items():
            if other != it.id and conflicts(want, lease.globs, shared_globs(cfg)):
                return Standing(WAITING, f"its files are held by {safe(other)}")
        return Standing(READY, "its files are free")
    if kind == TIME:
        due = clock.epoch(r["at"])
        if now >= due:
            return Standing(READY, "the wait is over")
        return Standing(WAITING, f"waits until {safe(r['at'])}")
    if kind == OPERATOR:
        return Standing(WAITING, "waits for an operator: `ddflow lanes resume <item>`")
    return Standing(READY, "nothing blocks it")


def queue(st: State, cfg: Config, now: float) -> list[tuple[dict[str, Any], Standing]]:
    """Open, unfinished parks: resume-ready first (they go ahead of fresh items), each group
    oldest first. Reclaimed and moot parks are left out: someone has the work, or it is done."""
    out = [(r, standing(st, cfg, r, now)) for r in open_parks(st)]
    out = [(r, s) for r, s in out if s.state in (READY, WAITING)]
    return sorted(out, key=lambda rs: (not rs[1].ready, rs[0]["at"], rs[0]["item"]))


def resume_ready(st: State, cfg: Config, now: float) -> list[str]:
    """The items to take up before any fresh one, in order: none with `[lanes] auto_resume = off`,
    which only lists a parked lane."""
    if cfg.lanes.auto_resume == "off":
        return []
    return [r["item"] for r, s in queue(st, cfg, now) if s.ready]


def overdue(st: State, cfg: Config, now: float) -> list[dict[str, Any]]:
    """Parks older than `[lanes].park_report_s` that are still open: reported, never silent.
    0 turns the report off."""
    limit = int(cfg.lanes.park_report_s)
    if limit <= 0:
        return []
    return [r for r in open_parks(st) if now - clock.epoch(r["at"]) >= limit]


def _fence(kind: str, ident: str, text: str, cfg: Config, by: str) -> str:
    cut = clip(text.strip(), cfg.lanes.brief_text_chars, marker=" ...", boundary="word")
    return P.fence(kind, ident, cut, P.Origin(P.AGENT, by=by), inline=False)


def unfinished_gates(it: Item, cfg: Config) -> list[str]:
    """The gates still to do, in pipeline order: those with no passed or skipped outcome."""
    return [
        g for g in pipeline_for(it, cfg) if getattr(it.gates.get(g), "outcome", "") not in SETTLED
    ]


def _notes(st: State, holder: str, cfg: Config) -> list[tuple[str, str]]:
    """The holder's newest session notes, as (id, text)."""
    n = cfg.lanes.brief_notes
    if n <= 0:
        return []
    sessions = [s for s in st.sessions.values() if s.agent == holder]
    sessions.sort(key=lambda s: s.started_at)
    flat = [(f"{s.id}#{x['seq']}", str(x["text"])) for s in sessions for x in s.notes]
    return flat[-n:]


def _work_attached(row: dict[str, Any], tree: dict[str, Any]) -> list[str]:
    """The brief's work section: the park-time lists, or the live reading when one is given
    (a live reading wins even when empty: the work was merged or cleaned since)."""
    commits = tree["commits"] if "commits" in tree else row["commits"]
    dirty = tree["dirty"] if "dirty" in tree else row["dirty"]
    lines = ["", "## Work attached", f"- worktree: {safe(row['worktree'])} (work ONLY there)"]
    lines.append(f"- branch: {safe(row['branch'])}")
    if "ahead" in tree and tree["ahead"] >= 0:
        lines.append(f"- commits ahead of the base: {int(tree['ahead'])}")
    for c in commits[:MAX_LISTED]:
        lines.append(f"  - {safe(c)}")
    if dirty:
        more = f", (+{len(dirty) - MAX_LISTED} more)" if len(dirty) > MAX_LISTED else ""
        lines.append("- uncommitted: " + ", ".join(safe(p) for p in dirty[:MAX_LISTED]) + more)
    return lines


def brief(
    st: State,
    cfg: Config,
    row: dict[str, Any],
    now: float,
    tree: dict[str, Any] | None = None,
) -> str:
    """The resume brief, derived from the log and (when given) a live reading of the tree:
    the unfinished gates in order, the work attached, the last notes and the next commands."""
    it = st.items.get(row["item"])
    item = safe(row["item"])
    s = standing(st, cfg, row, now)
    lines = [
        f"# Resume brief: {item}",
        "",
        P.DATA_RULE,
        "",
        f"Parked {safe(row['at'][:16])} by {safe(row['by']) or 'unknown'} ({safe(row['cause'])}); "
        f"lane {safe(row['holder'])}. Restore condition: {row['restore']['kind']}, "
        f"{Restore(**row['restore']).text()}. Now: {s.state} ({s.why}).",
    ]
    if row["reason"]:
        lines += [
            "",
            "## Why it was parked",
            _fence("park-reason", item, row["reason"], cfg, row["by"]),
        ]
    if it is None or it.removed or it.terminal:
        return "\n".join([*lines, "", "The item is finished or gone: nothing to resume."]) + "\n"
    todo = unfinished_gates(it, cfg)
    lines += [
        "",
        "## Objective",
        _fence("item-title", item, it.title, cfg, it.id),
        "",
        "## Remaining gates, in order",
        ", ".join(safe(g) for g in todo) or "none: every gate has an outcome; merge it",
        f"Already passed (not redone unless the reviewed tree changed): "
        f"{', '.join(safe(g) for g in row['gates']) or 'none'}",
    ]
    lines += _work_attached(row, tree or {})
    notes = _notes(st, row["holder"], cfg)
    if notes:
        lines += ["", "## Its last notes"]
        lines += [_fence("session-note", i, t, cfg, row["holder"]) for i, t in notes]
    lines += [
        "",
        "## Next",
        f"1. `ddflow claim {item}` (the parked lane's own identity needs no --force).",
        "2. In the worktree: `ddflow sync` to merge the base in, and `ddflow pins regenerate` "
        "if a pin file moved.",
        f"3. `ddflow gate status {item}`: run only the gates listed above; a gate whose reviewed "
        "tree is unchanged keeps its outcome.",
        f"4. `ddflow merge {item}`, then `ddflow complete {item}`.",
    ]
    return "\n".join(lines) + "\n"


def render(
    rows: Sequence[tuple[dict[str, Any], Standing]],
    now: float,
    *,
    old: Iterable[str] = (),
    advised: Iterable[str] | None = None,
) -> str:
    """One line per open park: the standing, the item, how long, and what it waits on."""
    if not rows:
        return "no lane is parked"
    flagged = set(old)
    advise = None if advised is None else set(advised)
    out = []
    for r, s in rows:
        tag = "parked"
        if s.ready:  # `[lanes] auto_resume = off` lists a ready lane without advising its resume
            tag = "RESUME-READY" if advise is None or r["item"] in advise else "ready"
        age = clock.fmt_age(max(0.0, now - clock.epoch(r["at"])))
        out.append(
            f"{tag:<12} {safe(r['item'])}  {age}  {safe(r['cause'])}  {s.why}"
            + ("  OVERDUE: report to the operator" if r["item"] in flagged else "")
        )
    return "\n".join(out)


def note_reclaimed(log, st: State, item_id: str, holder: str) -> Any:
    """The claim that takes a parked item back records `lane.resumed`: the parked lane's own
    identity, or an operator-authorised successor, needs no --force for it (the lease already
    lapsed). Nothing is recorded when nothing is parked on ``item_id``."""
    if _open(st, item_id) is None:
        return None
    return log.append("lane.resumed", item_id, {"by": holder})


def resume(log, st: State, item_id: str, by: str = "") -> Any:
    """Mark a park resumed by a person's or agent's explicit act (`lanes resume`)."""
    if _open(st, item_id) is None:
        raise ParkError(f"{item_id} is not parked")
    return log.append("lane.resumed", item_id, {"by": by})


def discard(log, st: State, item_id: str, reason: str, by: str = "") -> Any:
    """Give up parked work. Explicit by construction: it needs the item to be parked and a
    reason, and it is a logged event."""
    if _open(st, item_id) is None:
        raise ParkError(f"{item_id} is not parked: nothing to discard")
    if not reason.strip():
        raise ParkError("discarding parked work needs a reason: --reason '<why>'")
    return log.append("lane.discarded", item_id, {"by": by, "reason": reason.strip()[:500]})


__all__ = [
    "CAUSES",
    "DISCARDED",
    "KINDS",
    "RESUMED",
    "ParkError",
    "Restore",
    "Standing",
    "brief",
    "discard",
    "enabled",
    "measure",
    "note_reclaimed",
    "open_parks",
    "overdue",
    "park_lease",
    "parked_of",
    "queue",
    "render",
    "resume",
    "resume_ready",
    "standing",
    "unfinished_gates",
]
