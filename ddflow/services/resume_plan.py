"""RESUME LANES: the lanes a new control session could resume, as one bounded plan (RS-session-start-resume).

After a restart every harness subagent is gone, the log, the leases and the worktrees remain.
`build` folds what ddflow already knows into one row per lane: who owned it (`services.lanes.owner`:
dead owner, a restarted boot, a live peer), what it was told (the recorded launch directive, else the
harness transcript: `services.lane_directive`, `services.transcripts`), and what its tree holds
(the recovery scan's rows: uncommitted files, finished work that never merged). It is pure: no
write, no process, no clock of its own. `resume_plan_act` records the decisions and, in ``auto``
mode, takes the lanes; the surfaces (`ddflow brief`, the SessionStart hook, `ddflow status`,
`ddflow handoff`, `ddflow lanes resume`) print the same plan.

Classes, in the order a row is judged (the first that holds):

* ``PEER_LIVE``         the lane's owner is alive in another control session: listed read-only, never
                        taken (the owner epoch is the only way to take a lane, and only from a dead owner).
* ``DIRTY_TREE``        the lane's worktree holds uncommitted files (or could not be measured): inspect
                        it before anything resumes it; never taken unattended.
* ``FINISHED_UNMERGED`` the lane's item has every gate before ``merge`` done and commits ahead of its
                        base: the move is `ddflow merge`, which asks first; never taken unattended.
* ``RESTARTED_BOOT``    the owner died with a machine restart (its recorded boot id is not this one).
* ``DEAD_OWNER_ORPHAN`` the owner's process is gone on this boot (or silent past the ttl, elsewhere).
* ``LEASE_EXPIRING``    no owner on record, the agent stopped, its lease still runs: resume it under the
                        same identity before the lease lapses.

Every list is bounded by ``[recovery] max_rows`` and says how many it left out (r-bounded-everything).
"""

from __future__ import annotations

import shlex
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from ..config import Config
from ..core import clock as CK
from ..core import provenance as PV
from ..core.events import Event
from ..infra import procowner as PO
from . import lane_directive as LD
from .lanes import owner as OW

PEER_LIVE = "PEER_LIVE"
DIRTY_TREE = "DIRTY_TREE"
FINISHED_UNMERGED = "FINISHED_UNMERGED"
RESTARTED_BOOT = "RESTARTED_BOOT"
DEAD_OWNER_ORPHAN = "DEAD_OWNER_ORPHAN"
LEASE_EXPIRING = "LEASE_EXPIRING"
#: The classes in the order they are listed: what is takeable first, read-only peers last.
CLASSES = (
    RESTARTED_BOOT,
    DEAD_OWNER_ORPHAN,
    LEASE_EXPIRING,
    FINISHED_UNMERGED,
    DIRTY_TREE,
    PEER_LIVE,
)
#: The classes `auto` may take without asking: an owner is gone and nothing needs a person's judgment.
AUTO = frozenset({RESTARTED_BOOT, DEAD_OWNER_ORPHAN, LEASE_EXPIRING})

MODES = ("propose", "auto", "off")

#: A callable asked for a lane's recorded directive text: ``(lane) -> (text, source)``.
DirectiveReader = Callable[[str], tuple[str, str]]


def _excerpt(cfg: Config, text: str, source: str = "log") -> str:
    """One short fenced line of a directive: ``[to <lane>]`` stripped, cut at ``directive_chars``."""
    n = int(cfg.recovery.directive_chars)
    body = " ".join(LD.TARGET.sub("", text or "", count=1).split())
    if n <= 0 or not body:
        return ""
    cut = len(body) > n
    return PV.fence(
        "directive",
        "resume",
        body[:n] + ("…" if cut else ""),
        PV.Origin(PV.AGENT, "harness-transcript" if source == "transcript" else "log", ""),
    )


def directive_reader(
    events: Sequence[Event], cfg: Config, transcripts: Callable[[str], Any] | None = None
) -> DirectiveReader:
    """``lane -> (text, source)``: the recorded launch directive (source ``log``), else what the
    harness transcript says (source ``transcript``, unverified), else ("", "")."""
    recorded = LD.latest(events, cfg)

    def read(lane: str) -> tuple[str, str]:
        d = recorded.get(PV.clean(lane))
        if d and d.get("text"):
            return str(d["text"]), "log"
        if transcripts is not None:
            got = transcripts(lane)
            if getattr(got, "ok", False):
                return str(got.text), "transcript"
        return "", ""

    return read


def _item_of(items: Sequence[str]) -> str:
    return sorted(items)[0] if items else ""


def _tree_class(rec: Any, merge_only: bool) -> str:
    """DIRTY_TREE / FINISHED_UNMERGED for a recovery row, else ''."""
    if rec is None:
        return ""
    dirty = getattr(rec, "dirty_files", 0)
    if dirty != 0:  # uncommitted files, or -1: could not be measured (treat as holding work)
        return DIRTY_TREE
    if getattr(rec, "unmerged_commits", 0) > 0 and merge_only:
        return FINISHED_UNMERGED
    return ""


def _row(
    cls: str,
    lane: str,
    item: str,
    items_total: int,
    why: str,
    epoch: int,
    decided: bool,
    directive: tuple[str, str],
    cfg: Config,
    tree: str = "",
) -> dict[str, Any]:
    safe = PV.clean(lane)
    text, source = directive
    cmd = f"DDFLOW_AGENT={safe} ddflow lanes brief {safe}"
    if cls == FINISHED_UNMERGED:
        cmd = f"ddflow merge {PV.clean(item)}"
    elif cls == DIRTY_TREE:
        where = shlex.quote(PV.clean(tree)) if tree else f"<worktree of {PV.clean(item)}>"
        cmd = f"git -C {where} diff main"
    return {
        "lane": safe,
        "item": PV.clean(item),
        "items_total": items_total,
        "class": cls,
        "why": " ".join(why.split())[:200] if why else "",
        "epoch": epoch,
        "decided": decided,
        "auto": cls in AUTO and decided,
        "takeable": cls in AUTO or cls in (DIRTY_TREE, FINISHED_UNMERGED),
        "adopt": f"ddflow lanes adopt {safe} --epoch {epoch}" if cls != PEER_LIVE else "",
        "command": cmd if cls != PEER_LIVE else "",
        "directive": _excerpt(cfg, text, source),
        "directive_source": source,
    }


@dataclass
class _Ctx:
    """What judging one lane reads: the log, the state, the clock, this boot and the injected reads."""

    events: Sequence[Event]
    st: Any
    cfg: Config
    now: float
    boot: str
    owned: Mapping[str, OW.Owned]
    by_item: Mapping[str, Any]
    directive: DirectiveReader
    merge_only: Callable[[str], bool]
    stopped: Callable[[str], bool]


def _taken(ctx: _Ctx, lane: str, item: str, r: Mapping[str, Any]) -> dict[str, Any] | None:
    """A row for a lane this session adopted in ``auto`` whose lease shows no sign of life since
    (however long ago): the plan keeps it until it runs or its item is finished, so the launch text outlives the
    brief that first printed it. None otherwise."""
    rec = ctx.owned.get(lane)
    started = [
        e
        for e in ctx.events
        if e.kind == "lane.resume" and e.data.get("lane") == lane and e.data.get("outcome") == "started"
    ]  # fmt: skip
    if rec is None or not started:
        return None
    at = CK.epoch(started[-1].ts)
    if OW.beat(ctx.st, rec, lane) > at:
        return None
    cls = str(started[-1].data.get("class") or DEAD_OWNER_ORPHAN)
    why = "adopted by this session; no sign of life since: launch it"
    row = _row(
        cls, lane, item, r["items_total"], why, r["epoch"], True, ctx.directive(lane), ctx.cfg
    )
    return {**row, "adopt": "", "auto": False, "done": "adopted"}


def _owner_class(ctx: _Ctx, lane: str, r: Mapping[str, Any]) -> tuple[str, str, bool] | None:
    """(class, why, decided) of a lane whose owner is dead or missing; None: nothing to say."""
    if r["class"] == "unowned":
        if not ctx.stopped(lane):  # no owner and its agent is not known to have stopped
            return None
        return LEASE_EXPIRING, "no owner on record; the agent stopped, its lease still runs", True
    rec = ctx.owned.get(lane)
    moved = bool(rec and rec.boot_id and ctx.boot and rec.boot_id != ctx.boot)
    return (RESTARTED_BOOT if moved else DEAD_OWNER_ORPHAN), r["why"], bool(r["decided"])


def _tree_why(tree: str) -> str:
    return (
        "uncommitted work in its tree: inspect it first"
        if tree == DIRTY_TREE
        else "finished, only merge is left: merging asks first"
    )


def _lane_row(ctx: _Ctx, r: Mapping[str, Any]) -> dict[str, Any] | None:
    """The row of one owner-view row, or None when the lane has nothing to resume."""
    lane, items = r["lane"], list(r["items"])
    if not items:
        return None  # nothing unfinished
    item = _item_of(items)
    if r["class"] == "mine":  # taken at a session start and not seen alive since: still to launch
        return _taken(ctx, lane, item, r)
    if r["class"] == "peer":
        return _row(
            PEER_LIVE, lane, item, r["items_total"], r["why"], r["epoch"], True, ("", ""), ctx.cfg
        )
    got = _owner_class(ctx, lane, r)
    if got is None:
        return None
    cls, why, decided = got
    tree = _tree_class(ctx.by_item.get(item), ctx.merge_only(item))
    if tree:
        cls, why = tree, f"{why}; {_tree_why(tree)}"
    where = getattr(ctx.by_item.get(item), "worktree", "")
    return _row(
        cls, lane, item, r["items_total"], why, r["epoch"], decided, ctx.directive(lane), ctx.cfg,
        where,
    )  # fmt: skip


def build(
    events: Sequence[Event],
    st: Any,
    cfg: Config,
    now: float,
    here: PO.Instance | None,
    *,
    recovery: Sequence[Any] = (),
    stopped: Callable[[str], bool] | None = None,
    directive: DirectiveReader | None = None,
    merge_only: Callable[[str], bool] | None = None,
    show_all: bool = False,
) -> dict[str, Any]:
    """The plan: ``{"mode", "rows", "more", "total", "counts", "ask", "boot"}``.

    ``recovery`` are the recovery scan's rows (dirty files, unmerged commits, by item); ``stopped``
    says whether a lane with no owner on record stopped while its lease still runs; ``directive``
    reads a lane's directive; ``merge_only(item)`` says whether only ``merge`` is left in the
    item's pipeline. With ``show_all`` the row cap is lifted."""
    mode = cfg.recovery.session_start
    boot = PO.boot_id()
    base: dict[str, Any] = {
        "mode": mode, "rows": [], "more": 0, "total": 0, "counts": {}, "ask": False,
        "boot": boot[:8],
    }  # fmt: skip
    if mode == "off":
        return base
    ctx = _Ctx(
        events, st, cfg, now, boot, OW.latest(events),
        {getattr(r, "item", ""): r for r in recovery},
        directive or (lambda lane: ("", "")),
        merge_only or (lambda item: False),
        stopped or (lambda lane: False),
    )  # fmt: skip
    view = OW.view(events, st, cfg, now, here, show_all=True)
    rows = [row for r in view["rows"] if (row := _lane_row(ctx, r))]
    rows.sort(key=lambda x: (CLASSES.index(x["class"]), x["lane"]))
    counts = {c: n for c in CLASSES if (n := sum(1 for x in rows if x["class"] == c))}
    if all(x["class"] == PEER_LIVE for x in rows):  # only live peers, or nothing: say nothing
        return {**base, "counts": counts}
    cap = int(cfg.recovery.max_rows)
    shown = rows if show_all or cap <= 0 else rows[:cap]
    asked = mode == "auto" and counts.get(RESTARTED_BOOT, 0) > int(cfg.recovery.ask_lanes)
    return {
        **base, "rows": shown, "more": len(rows) - len(shown), "total": len(rows),
        "counts": counts, "ask": asked,
    }  # fmt: skip


def render_lines(plan: Mapping[str, Any], dispatch: str = "") -> list[str]:
    """The RESUME LANES section as markdown lines ([] when there is nothing to resume)."""
    rows = plan.get("rows") or []
    if not rows:
        return []
    n = plan["total"]
    auto = plan["mode"] == "auto"
    out = [f"## RESUME LANES ({n})", ""]
    how = f" ({PV.clean(dispatch)})" if dispatch else ""
    if auto and not plan.get("ask"):
        out.append(
            "Taken for you (rows marked adopted); start each under its own name with your "
            f"harness's agent tool{how}, prompt = its directive, heartbeat first."
        )
    else:
        out.append(
            "Ask the operator ONCE: resume all, pick, or leave. Then per lane: run its adopt, "
            f"start it under the SAME name with your agent tool{how}, prompt = its directive, "
            "heartbeat first."
        )
    for r in rows:
        tag = r.get("done") or ""
        head = f"- **{r['lane']}** {r['class']} {r['item']}"
        if r["items_total"] > 1:
            head += f" (+{r['items_total'] - 1})"
        head += f": {r['why']}" if r["why"] else ""
        out.append(head + (f" [{tag}]" if tag else ""))
        if r["class"] == PEER_LIVE:
            continue
        step = (r["adopt"] if r["class"] in AUTO else "") or r["command"]
        line = f"  `{step}`"
        if r["directive"]:
            line += f" · {r['directive']}"
        else:
            line += " · no directive recorded: `ddflow lanes brief " + r["lane"] + "`"
        out.append(line)
    if plan["more"]:
        out.append(f"- _{plan['more']} more: `ddflow lanes resume` lists them all._")
    out.append("")
    return out


def status_line(plan: Mapping[str, Any]) -> str:
    """One line for `ddflow status`: how many lanes can be resumed and the command ('' for none)."""
    n = len([r for r in plan.get("rows") or [] if r["class"] != PEER_LIVE])
    if not n and not plan.get("more"):
        return ""
    total = plan["total"] - int(plan["counts"].get(PEER_LIVE, 0))
    return f"{total} lane(s) can be resumed: `ddflow lanes resume`"
