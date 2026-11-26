"""The dependency tree of phases, tasks and bugs (DX-tree-command): a pure core.

`build` reads the folded `State` and the scheduler's own blocker projection (`Status` per item,
made from `core.schedule.plan` by `statuses`: what `next` and `status` already compute) and
returns a bounded `Tree` of rows. It does no I/O and changes nothing: the renderers
(`services/tree_render.py`) and the surfaces are separate. One pass builds what is needed (the
children of every item, the reverse-needs index, the phase counts); nothing is re-folded per
node and no per-item lookup runs.

Views (`Opts`): ``phases`` (default: the open phases with counts and their needs), ``phase``
(the tasks of one phase, a bug under its fix task), ``item`` (its dependency tree: ``up`` what it
waits for, ``down`` what waits for it, to ``depth``) and ``critical`` (the longest chain of open
work, below one item or in the whole queue). A shared sub-tree is printed once and referenced
(``see above``), a cycle is marked once and not followed, a need outside the queue is ``missing``.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass, field, replace

from .model import RUNNING, State
from .records import Item

SEE_ABOVE, CYCLE, MISSING = "see above", "cycle", "missing"
OPEN_TOTAL = "(open)"  #: the phase counts' not-done total; never a status label


@dataclass(frozen=True)
class Status:
    """What the scheduler's projection says of one item: ``kind`` is ready | blocked | held |
    running | review; ``waiting_on`` the ids it waits for; ``detail`` a short reason (who holds
    it, or which cap)."""

    kind: str
    waiting_on: tuple[str, ...] = ()
    detail: str = ""


@dataclass(frozen=True)
class Opts:
    phase: str = ""
    item: str = ""
    up: bool = False
    down: bool = False
    critical: bool = False
    depth: int = 3
    states: tuple[str, ...] = ()
    tag: str = ""
    wave: int | None = None
    bugs: bool = True
    max_rows: int = 0  #: 0 = unbounded


@dataclass(frozen=True)
class Row:
    id: str
    kind: str  #: phase | task | doc | research | job | bug | missing
    title: str
    state: str  #: the record's own state (open, running, done ...)
    status: (
        str  #: ready | blocked | held | running | review | done | phase | open | a bug's severity
    )
    depth: int
    waiting_on: tuple[str, ...] = ()
    mark: str = ""  #: see above | cycle | missing | "+N" hidden below the depth cut
    note: str = ""
    parent: str = ""  #: the row this one hangs under ("" for a root)


@dataclass
class Tree:
    view: str
    root: str = ""
    direction: str = ""
    rows: list[Row] = field(default_factory=list)
    total: int = 0
    truncated: int = 0
    hint: str = ""


def statuses(plan) -> dict[str, Status]:
    """The blocker projection of a `core.schedule.Plan`, one `Status` per item it classified."""
    out: dict[str, Status] = {}
    for it in plan.ready:
        out[it.id] = Status("ready")
    for it in plan.running:
        holder = it.lease.holder if it.lease else ""
        out[it.id] = Status("running", (), f"held by {holder}" if holder else "")
    for it in plan.review:
        out[it.id] = Status("review")
    capped = set(getattr(plan, "capped", ()))
    for b in plan.blocked:
        if b.item in capped:
            # Held back by a parallelism cap (or the reserved slots) only: the scheduler names
            # EVERY item in flight as its `waiting_on` so that a waiter registers against any
            # release (B40386f7a40). Those are not its dependencies: a dependency view printing
            # them as "waits for" draws a wrong tree (Btree-cap-waits-for). Its needs are met
            # (it passed every other filter), so it waits for nothing in the tree.
            cap = getattr(plan, "cap_note", "") or "the parallelism cap"
            out[b.item] = Status("held", (), f"held by {cap}; a named claim is not capped")
            continue
        out[b.item] = Status("blocked", tuple(b.waiting_on), b.detail or b.reason)
    return out


def _status(it: Item, status: Mapping[str, Status]) -> tuple[str, Status | None]:
    if it.terminal:
        return "done", None
    if it.kind == "phase":
        return "phase", status.get(it.id)
    got = status.get(it.id)
    if got is not None:
        return got.kind, got
    return ("running" if it.state == RUNNING else "open"), None


def _matches(it: Item, label: str, opts: Opts) -> bool:
    if opts.states and not any(
        s == label or (s == "open" and label != "done") for s in opts.states
    ):
        return False
    if opts.tag and opts.tag not in it.tags:
        return False
    return not (opts.wave is not None and f"wave:{opts.wave}" not in it.tags)


class _Index:
    """Everything one pass over the state yields: children, reverse needs, phase of each task,
    the open bugs under their fix task."""

    def __init__(self, state: State) -> None:
        self.state = state
        self.live = {k: v for k, v in state.items.items() if not v.removed}
        self.children: dict[str, list[str]] = {}
        self.dependents: dict[str, list[str]] = {}
        for iid, it in self.live.items():
            if it.parent in self.live:
                self.children.setdefault(it.parent, []).append(iid)
            for need in it.needs:
                self.dependents.setdefault(need, []).append(iid)
        self.bugs: dict[str, list[str]] = {}
        for bid, bug in state.bugs.items():
            if bug.open and bug.fix_task:
                self.bugs.setdefault(bug.fix_task, []).append(bid)

    def phase_of(self, it: Item, memo: dict[str, str]) -> str:
        path: list[str] = []
        cur = it
        while cur.kind != "phase" and cur.parent in self.live and cur.id not in memo:
            path.append(cur.id)
            cur = self.live[cur.parent]
        root = cur.id if cur.kind == "phase" else memo.get(cur.id, "")
        for n in path:
            memo[n] = root
        return root


class _Emit:
    """Rows in order, with the shared-sub-tree and cycle bookkeeping of one walk."""

    def __init__(self, index: _Index, status: Mapping[str, Status], opts: Opts) -> None:
        self.index, self.status, self.opts = index, status, opts
        self.rows: list[Row] = []
        self.expanded: set[str] = set()

    def row(self, iid: str, depth: int, parent: str, mark: str = "", note: str = "") -> Row:
        it = self.index.live.get(iid)
        if it is None:
            r = Row(iid, "missing", "", "missing", "missing", depth, (), MISSING, note, parent)
        else:
            label, st = _status(it, self.status)
            r = Row(
                iid, it.kind, it.title, it.state, label, depth,
                st.waiting_on if st else (), mark,
                note or (st.detail if st and label in ("running", "held") else ""), parent,
            )  # fmt: skip
        self.rows.append(r)
        return r

    def bug_rows(self, task: str, depth: int) -> None:
        if not self.opts.bugs:
            return
        for bid in self.index.bugs.get(task, ()):
            bug = self.index.state.bugs[bid]
            self.rows.append(
                Row(bid, "bug", bug.title or bug.summary[:70], "open", bug.severity or "-", depth,
                    (), "", "", task)
            )  # fmt: skip

    def walk(self, iid: str, depth: int, parent: str, edges, path: frozenset[str]) -> None:
        """One node of an item view: ``edges(id)`` are its next ids (needs up, dependents down)."""
        nxt = list(edges(iid)) if iid in self.index.live else []
        if iid in path:
            self.row(iid, depth, parent, CYCLE)
            return
        if iid in self.expanded:
            self.row(iid, depth, parent, SEE_ABOVE)
            return
        if iid in self.index.live and depth >= self.opts.depth and nxt:
            self.row(iid, depth, parent, f"+{len(nxt)}")  # cut here: not expanded, so not "above"
            return
        self.expanded.add(iid)
        self.row(iid, depth, parent)
        for n in nxt:
            self.walk(n, depth + 1, iid, edges, path | {iid})


def _phase_counts(ix: _Index, status: Mapping[str, Status]) -> dict[str, dict[str, int]]:
    memo: dict[str, str] = {}
    counts: dict[str, dict[str, int]] = {}
    for it in ix.live.values():
        if not it.is_work:
            continue
        label, _ = _status(it, status)
        bucket = counts.setdefault(ix.phase_of(it, memo), {})
        if label != "done":
            bucket[OPEN_TOTAL] = bucket.get(OPEN_TOTAL, 0) + 1
        bucket[label] = bucket.get(label, 0) + 1
    return counts


def _phases_view(ix: _Index, status: Mapping[str, Status], opts: Opts) -> list[Row]:
    counts = _phase_counts(ix, status)
    out: list[Row] = []
    for iid, it in ix.live.items():
        if it.kind != "phase":
            continue
        label, st = _status(it, status)
        if not (opts.states or label != "done") or not _matches(it, label, opts):
            continue
        c = counts.get(iid, {})
        bits = [
            f"{'open' if k == OPEN_TOTAL else k} {c[k]}"
            for k in (OPEN_TOTAL, "ready", "blocked", "held", "running", "review", "done")
            if c.get(k)
        ]
        needs = [
            n + (" (open)" if n in ix.live and not ix.live[n].terminal else "") for n in it.needs
        ]
        note = " · ".join(bits) + (f"  needs {', '.join(needs)}" if needs else "")
        out.append(
            Row(iid, "phase", it.title, it.state, label, 0, st.waiting_on if st else (), "", note)
        )
    return out


def _phase_view(ix: _Index, status: Mapping[str, Status], opts: Opts) -> list[Row]:
    em = _Emit(ix, status, opts)

    def visit(iid: str, depth: int, parent: str) -> None:
        it = ix.live[iid]
        label, _ = _status(it, status)
        if _matches(it, label, opts):
            em.row(iid, depth, parent)
            em.bug_rows(iid, depth + 1)
        for kid in ix.children.get(iid, ()):
            visit(kid, depth + 1 if _matches(it, label, opts) else depth, iid)

    if opts.phase in ix.live:
        for kid in ix.children.get(opts.phase, ()):
            visit(kid, 0, "")
    return em.rows


def _drain(needs: dict[str, list[str]]) -> list[str]:
    """Kahn's order, leaves first, of the open items by their open needs; an item in a cycle (or
    needing one) never reaches indegree 0 and is left out."""
    indeg = {i: len(ns) for i, ns in needs.items()}
    users: dict[str, list[str]] = {}
    for i, ns in needs.items():
        for n in ns:
            users.setdefault(n, []).append(i)
    order: list[str] = []
    queue = deque(i for i, d in indeg.items() if d == 0)
    while queue:
        cur = queue.popleft()
        order.append(cur)
        for u in users.get(cur, ()):
            indeg[u] -= 1
            if indeg[u] == 0:
                queue.append(u)
    return order


def _chain(ix: _Index, status: Mapping[str, Status], root: str) -> list[str]:
    """The longest chain of open work upward from ``root`` (or anywhere when "" ): sink first."""
    openset = {i for i, it in ix.live.items() if it.is_work and not it.terminal}
    needs = {i: [n for n in ix.live[i].needs if n in openset] for i in openset}
    best: dict[str, tuple[int, str]] = {}
    for i in _drain(needs):  # best[i] = (chain length down from i, its first need)
        pick = max(((best[n][0], n) for n in needs[i] if n in best), default=(0, ""))
        best[i] = (pick[0] + 1, pick[1])
    if root and root not in best:  # not open work, or caught in a cycle: its own row, no stand-in
        return [root] if root in ix.live else []
    start = root or max(best, key=lambda i: (best[i][0], i), default="")
    chain: list[str] = []
    while start:
        chain.append(start)
        start = best[start][1]
    return chain


def _critical_view(ix: _Index, status: Mapping[str, Status], opts: Opts) -> list[Row]:
    em = _Emit(ix, status, opts)
    parent = ""
    for depth, iid in enumerate(_chain(ix, status, opts.item)):
        em.row(iid, depth, parent)
        parent = iid
    return em.rows


def _item_view(ix: _Index, status: Mapping[str, Status], opts: Opts) -> tuple[list[Row], str]:
    em = _Emit(ix, status, opts)
    if opts.down and not opts.up:
        em.walk(opts.item, 0, "", lambda i: ix.dependents.get(i, ()), frozenset())
        return em.rows, "down"
    em.walk(opts.item, 0, "", lambda i: ix.live[i].needs, frozenset())
    if opts.down:  # both: what it waits for, then what waits for it (its own walk, so nothing below
        # a node reached both ways is hidden; a node already printed above is marked `see above` but its own dependents are still listed)
        seen = {r.id for r in em.rows}
        down = _Emit(ix, status, opts)
        down.walk(opts.item, 0, "", lambda i: ix.dependents.get(i, ()), frozenset())
        em.rows += [
            replace(r, mark=SEE_ABOVE) if r.id in seen and not r.mark else r for r in down.rows[1:]
        ]
        return em.rows, "both"
    return em.rows, "up"


def _hint(view: str, opts: Opts, hidden: int) -> str:
    if view == "phases":
        narrow = "--phase P, --state S or --tag T"
    elif view == "phase":
        narrow = "--item ID, --state S, --wave N or --no-bugs"
    else:
        narrow = "--depth N, --item ID or --state S"
    return f"{hidden} more row(s): narrow with {narrow}, or raise --max-rows"


def build(state: State, status: Mapping[str, Status], opts: Opts) -> Tree:
    """The tree of ``opts``' view over ``state`` (pure; see the module docstring)."""
    ix = _Index(state)
    direction = ""
    if opts.critical:
        view, rows = "critical", _critical_view(ix, status, opts)
    elif opts.item:
        view = "item"
        rows, direction = _item_view(ix, status, opts)
    elif opts.phase:
        view, rows = "phase", _phase_view(ix, status, opts)
    else:
        view, rows = "phases", _phases_view(ix, status, opts)
    tree = Tree(view=view, root=opts.item or opts.phase, direction=direction, total=len(rows))
    keep = rows if opts.max_rows <= 0 else rows[: opts.max_rows]
    tree.rows = keep
    tree.truncated = len(rows) - len(keep)
    if tree.truncated:
        tree.hint = _hint(view, opts, tree.truncated)
    return tree
