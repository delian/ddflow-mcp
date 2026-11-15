"""Lane chains: the offline sequence an orchestrator places in ONE lane (AD-lane-chain-model).

The operator's rule: items that depend on each other, or that write the same files, run one
after another in the SAME lane; everything else runs in parallel lanes. `co_location_hints`
cannot say that: it clusters only the READY items, so a dependent that is not ready yet is
invisible, and over a real queue it returns one component of 110 items, a hint and not a
lane. `chains` reads the open queue instead and returns ordered, bounded sequences.

* **Edges.** `needs` (inherited ones too, a phase dependency standing for the open tasks
  under that phase) and DIRECT glob overlap between two items, minus `[lease]` shared globs
  and `[lanes].chain_exclude_globs`.
* **Order.** Dependency depth (the wave, from `needs` alone, so a stale `wave:N` tag cannot
  mislead), then bugs first, then priority, then id. Every edge points forward in that
  order, so the order is a topological one and an overlap edge can never close a cycle.
* **Chains are paths.** Walking that order, an item extends a chain whose last item is one
  of its predecessors (a `needs` one first, then the latest), so every step has a direct
  reason; with none to extend it starts a chain of its own, so independent dependents of one
  item run in parallel lanes after it. A chain is cut at `chain_max_items` (D-autodrive-
  answers: 6) and, once `chain_max_est_tokens` is set, at that many estimated tokens.
  Unknown is not unlimited: with a token budget set, an item nothing estimates counts as the
  whole budget and stands alone.
* **After edges.** Every edge between two chains makes the later one carry `after` naming the
  earlier ones (transitively reduced). Two chains with overlapping globs are therefore always
  ordered, so no two lanes hold the same file at once by construction; an extension that
  would make two chains wait for each other is refused, so the chain graph is acyclic.

Pure: it reads the state, the config and the arguments it is given and writes nothing.
"""

from __future__ import annotations

from bisect import bisect_left
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field

from ...config import Config
from ..admission import is_shared, shared_globs
from ..globs import overlap as globs_overlap
from ..graph import find_cycles
from ..model import OPEN, Item, State
from ._readiness import dep_status, inherited_deps
from ._resources import bug_items


@dataclass(frozen=True)
class Budget:
    """How far a chain may run: items, and (once estimates exist) estimated tokens.

    ``max_est_tokens`` 0 is UNSET: no token cut. ``est_tokens`` maps an item id to its
    estimate; an id missing from it is unknown. ``exclude_globs`` are globs that make no
    overlap edge (hub files every item touches), like `[lease] shared_globs`.
    """

    max_items: int = 6  # = [lanes].chain_max_items (D-autodrive-answers); a test holds them equal
    max_est_tokens: int = 0
    est_tokens: Mapping[str, int] = field(default_factory=dict)
    exclude_globs: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.max_items < 1:
            raise ValueError(f"max_items must be at least 1, not {self.max_items!r}")
        if self.max_est_tokens < 0:
            raise ValueError(
                f"max_est_tokens must be 0 (unset) or more, not {self.max_est_tokens!r}"
            )

    @classmethod
    def from_config(cls, cfg: Config, est_tokens: Mapping[str, int] | None = None) -> Budget:
        """The budget `[lanes]` sets: `chain_max_items`, `chain_max_est_tokens`,
        `chain_exclude_globs`."""
        lanes = cfg.lanes
        return cls(
            max_items=lanes.chain_max_items,
            max_est_tokens=lanes.chain_max_est_tokens,
            est_tokens=dict(est_tokens or {}),
            exclude_globs=tuple(lanes.chain_exclude_globs),
        )

    def cost(self, item_id: str) -> int | None:
        """What ``item_id`` counts against the token budget; ``None`` when unknown."""
        return self.est_tokens.get(item_id)


@dataclass
class Link:
    """One step of a chain: ``item`` follows ``after`` for ``reasons`` (``needs:X``,
    ``globs:a<>b``: the edge from ``after`` to ``item``)."""

    item: str
    after: str
    reasons: list[str]

    def as_dict(self) -> dict:
        return {"item": self.item, "after": self.after, "reasons": list(self.reasons)}


@dataclass
class Chain:
    """Items to run in one lane, in this order."""

    id: str
    items: list[str]
    links: list[Link] = field(default_factory=list)
    #: Chains that must finish first (direct ones only; the rest follow transitively).
    after: list[str] = field(default_factory=list)
    #: Dependencies of its items that are open and are not in any chain here (running in
    #: another lane, outside the scope, unknown, in another repository).
    waits_on: list[str] = field(default_factory=list)
    #: Can the head be started now: ready (when the ready set is given) and nothing before it.
    startable: bool = False
    #: The sum of the items' estimates; ``None`` when any of them is unknown.
    est_tokens: int | None = None

    def as_dict(self) -> dict:
        return {
            "id": self.id,
            "items": list(self.items),
            "links": [ln.as_dict() for ln in self.links],
            "after": list(self.after),
            "waits_on": list(self.waits_on),
            "startable": self.startable,
            "est_tokens": self.est_tokens,
        }


@dataclass
class ChainPlan:
    """The chains, the dependency cycles left out of them, and the budget they were cut by."""

    chains: list[Chain]
    cycles: list[list[str]]
    budget: Budget

    def as_dict(self, limit: int = 0) -> dict:
        """The wire form. ``limit`` keeps only the first chains (0: all): an `after` edge names
        an earlier chain only, so a prefix never names a chain that was cut."""
        shown = self.chains[:limit] if limit else self.chains
        return {
            "chains": [c.as_dict() for c in shown],
            "chains_total": len(self.chains),
            "cycles": [list(c) for c in self.cycles],
            "max_items": self.budget.max_items,
            "max_est_tokens": self.budget.max_est_tokens,
        }


def chains(
    state: State,
    cfg: Config,
    scope: Collection[str] | None = None,
    budget: Budget | None = None,
    ready: Collection[str] | None = None,
) -> ChainPlan:
    """Ordered same-lane chains over the open work items of ``state``.

    ``scope`` limits the items chained (``None``: every open work item); ``ready`` is the
    ready set `plan` offered, so a chain says whether its head can start now (``None``: a
    head with nothing it waits on). ``budget`` defaults to `Budget.from_config`.
    """
    budget = budget or Budget.from_config(cfg)
    cand, needs, waits, cycles = _graph(state, cfg, scope)
    depth = _depth(needs)
    bugs = bug_items(state, cfg)
    rank = {i: (depth[i], 0 if i in bugs else 1, cand[i].priority, i) for i in cand}
    order = sorted(cand, key=rank.__getitem__)
    touching = _overlaps(cand, order, shared_globs(cfg) + list(budget.exclude_globs))

    # Every edge points from the earlier item to the later one.
    pred: dict[str, set[str]] = {i: set(ns) for i, ns in needs.items()}
    for u, v in touching:
        pred[v].add(u)

    segments, before, anc = _paths(order, pred, needs, budget)
    # Chains numbered so that every `after` names a LOWER number: a prefix of the list (the
    # row cap) is then closed under `after`. Fewer ancestors first; a chain's ancestors are
    # all strictly fewer than its own, so this is a topological order, ties by creation.
    rank = sorted(range(len(segments)), key=lambda c: (len(anc[c]), c))
    new_of = {old: n for n, old in enumerate(rank)}
    direct = _reduce(before, anc)
    out = [Chain(id=f"c{n + 1}", items=list(segments[old])) for n, old in enumerate(rank)]
    for n, old in enumerate(rank):
        c = out[n]
        c.links = _links(c.items, needs, touching)
        c.waits_on = sorted({w for i in c.items for w in waits[i]})
        c.est_tokens = _est(c.items, budget)
        c.after = [out[q].id for q in sorted(new_of[p] for p in direct[old])]
        c.startable = _startable(c, ready)
    return ChainPlan(out, cycles, budget)


def _startable(c: Chain, ready: Collection[str] | None) -> bool:
    """A chain can start when nothing comes before it and its head is ready (the ready set,
    when given; else when the head waits on nothing outside the chains)."""
    if c.after:
        return False
    return c.items[0] in ready if ready is not None else not c.waits_on


def _graph(
    state: State, cfg: Config, scope: Collection[str] | None
) -> tuple[dict[str, Item], dict[str, set[str]], dict[str, list[str]], list[list[str]]]:
    """The candidates without the ones on a dependency cycle, what each needs among them, what
    each waits on outside them, and the cycles found."""
    cand = _candidates(state, scope)
    ids = set(cand)
    deps = {i: _deps(state, cfg, cand[i], ids) for i in cand}
    cycles = find_cycles(cand, lambda it: list(deps[it.id]["in"]))
    on_cycle = {i for cyc in cycles for i in cyc}
    cand = {i: it for i, it in cand.items() if i not in on_cycle}
    needs = {i: {x for x in deps[i]["in"] if x in cand} for i in cand}
    waits = {
        i: sorted({*deps[i]["out"], *(x for x in deps[i]["in"] if x in on_cycle)}) for i in cand
    }
    return cand, needs, waits, cycles


def chain_scope(
    state: State, cfg: Config, seeds: Collection[str], within: Collection[str] | None = None
) -> set[str]:
    """The seeds and every open work item that comes after them: the items to chain when only
    some can start now. Chaining the whole open queue would join nearly all of it through
    hub globs into one blob; a lane needs the work that can start (``seeds``, the ready set)
    and what waits behind it. ``within`` limits the items looked at (``None``: all open work)."""
    cand = _candidates(state, within)
    ids = set(cand)
    after: dict[str, set[str]] = {}
    for i, it in cand.items():
        for d in _deps(state, cfg, it, ids)["in"]:
            after.setdefault(d, set()).add(i)
    todo = [s for s in seeds if s in cand]
    seen = set(todo)
    while todo:
        for nxt in after.get(todo.pop(), ()):
            if nxt not in seen:
                seen.add(nxt)
                todo.append(nxt)
    return seen


def _candidates(state: State, scope: Collection[str] | None) -> dict[str, Item]:
    """The items to chain: open work, not removed, in ``scope`` when one is given. A running,
    reviewed, blocked or finished item is in another lane's hands or behind us."""
    return {
        it.id: it
        for it in state.live_items()
        if it.is_work and it.state == OPEN and (scope is None or it.id in scope)
    }


def _deps(state: State, cfg: Config, it: Item, cand_ids: set[str]) -> dict[str, list[str]]:
    """The open items ``it`` waits on, split into ``in`` (candidates: they become edges) and
    ``out`` (open and not chained here: a wait). A dependency on an umbrella or a phase
    stands for the open work items below it."""
    inside: list[str] = []
    outside: list[str] = []
    for _owner, dep in inherited_deps(state, it, cfg):
        if dep == it.id:
            continue
        if dep in cand_ids:
            inside.append(dep)
            continue
        ok, _why = dep_status(state, dep, cfg)
        if ok:
            continue
        below = state.open_descendants(dep) if dep in state.items else []
        work = [d for d in below if d.is_work]
        inside.extend(d.id for d in work if d.id in cand_ids and d.id != it.id)
        if not work or any(d.id not in cand_ids for d in work):
            outside.append(dep)
    return {"in": sorted(set(inside)), "out": sorted(set(outside))}


def _depth(needs: Mapping[str, set[str]]) -> dict[str, int]:
    """Dependency depth: 0 with nothing to wait on, else 1 + the deepest item it needs.
    Iterative and acyclic by the caller's guarantee (cycles are removed first)."""
    depth: dict[str, int] = {}
    for root in sorted(needs):
        stack = [root]
        while stack:
            n = stack[-1]
            if n in depth:
                stack.pop()
                continue
            pending = [d for d in needs[n] if d not in depth]
            if pending:
                stack.extend(pending)
                continue
            depth[n] = 1 + max((depth[d] for d in needs[n]), default=-1)
            stack.pop()
    return depth


def _anchor(glob: str) -> str:
    """A glob up to its first wildcard: what any path it covers starts with. Two globs can
    overlap only when one anchor starts with the other, or one has no anchor at all
    (`core.globs.overlap`: an exact match, either matching the other, or a shared literal
    prefix, and the first two imply one); the candidate index below relies on exactly that,
    and a test checks it against the brute-force pairs."""
    g = glob.lstrip("/")
    cut = min((i for i in (g.find(w) for w in "*?[") if i != -1), default=len(g))
    return g[:cut]


def _candidate_pairs(mine: Mapping[str, list[str]], pos: Mapping[str, int]) -> set[tuple[str, str]]:
    """Pairs of items whose globs might overlap, found by anchor instead of by comparing every
    item with every other (a queue of thousands, where most globs share a few directories)."""
    by_anchor: dict[str, set[str]] = {}
    wild: set[str] = set()
    for u, globs in mine.items():
        for g in globs:
            a = _anchor(g)
            if a:
                by_anchor.setdefault(a, set()).add(u)
            else:
                wild.add(u)
    anchors = sorted(by_anchor)
    pairs: set[tuple[str, str]] = set()

    def add(u: str, others: Collection[str]) -> None:
        for v in others:
            if v != u:
                pairs.add((u, v) if pos[u] < pos[v] else (v, u))

    for u in wild:
        add(u, mine)
    for u, globs in mine.items():
        for g in globs:
            a = _anchor(g)
            if not a:
                continue
            add(u, wild)
            for k in range(1, len(a) + 1):
                add(u, by_anchor.get(a[:k], ()))
            for q in anchors[bisect_left(anchors, a) :]:
                if not q.startswith(a):
                    break
                add(u, by_anchor[q])
    return pairs


def _overlaps(
    cand: Mapping[str, Item], order: list[str], shared: list[str]
) -> dict[tuple[str, str], tuple[str, str]]:
    """Direct glob overlap between two candidates, as ``(earlier, later) -> (their globs)``;
    a glob inside ``shared`` overlaps nothing (the rule of `admission.conflicts`, applied
    once per glob here rather than once per pair)."""
    mine = {i: sorted({g for g in cand[i].globs if not is_shared(g, shared)}) for i in order}
    mine = {i: gs for i, gs in mine.items() if gs}
    pos = {i: n for n, i in enumerate(order)}
    found: dict[tuple[str, str], tuple[str, str]] = {}
    for u, v in sorted(_candidate_pairs(mine, pos), key=lambda p: (pos[p[0]], pos[p[1]])):
        for g in mine[u]:
            hit = next((h for h in mine[v] if globs_overlap(g, h)), None)
            if hit is not None:
                found[(u, v)] = (g, hit)
                break
    return found


def _cost(budget: Budget, item: str) -> int:
    """What ``item`` counts against the token budget: 0 when none is set, the whole budget
    when it is set and nothing estimates the item (unknown is not unlimited)."""
    if not budget.max_est_tokens:
        return 0
    known = budget.cost(item)
    return budget.max_est_tokens if known is None else known


def _paths(
    order: list[str],
    pred: Mapping[str, set[str]],
    needs: Mapping[str, set[str]],
    budget: Budget,
) -> tuple[list[list[str]], list[set[int]], list[set[int]]]:
    """Cover the items with chains that are PATHS of the edge set; also the chain-level
    ``before`` sets (chain -> chains holding an item it follows) and ``anc`` (those,
    transitively).

    Items are placed in ``order``. An item extends a chain whose last item is one of its
    predecessors, the chain being within the budget, so each step has a direct reason; it
    prefers a `needs` predecessor, then the latest one. It starts a chain of its own
    otherwise, so independent dependents of one item run in parallel lanes after it. An
    extension that would make two chains wait for each other (an item of one needing an item
    of the other, and the other way round) is refused: the chain graph stays acyclic."""
    segs: list[list[str]] = []
    spent: list[int] = []
    before: list[set[int]] = []
    anc: list[set[int]] = []  # chain -> every chain that must finish first
    desc: list[set[int]] = []  # chain -> every chain that must wait for it
    chain_of: dict[str, int] = {}
    pos = {i: n for n, i in enumerate(order)}
    for v in order:
        cost = _cost(budget, v)
        waits_for = {chain_of[u] for u in pred[v]}
        best: tuple[tuple[bool, int], int] | None = None
        for u in pred[v]:
            c = chain_of[u]
            if segs[c][-1] != u or len(segs[c]) >= budget.max_items:
                continue
            if budget.max_est_tokens and spent[c] + cost > budget.max_est_tokens:
                continue
            if desc[c] & (waits_for - {c}):
                continue  # a chain that already waits for c cannot also be before it
            key = (u in needs[v], pos[u])
            if best is None or key > best[0]:
                best = (key, c)
        if best is None:
            c = len(segs)
            for table in (segs, before, anc, desc):
                table.append([] if table is segs else set())
            spent.append(0)
        else:
            c = best[1]
        segs[c].append(v)
        spent[c] += cost
        chain_of[v] = c
        for p in waits_for - {c}:
            if p not in anc[c]:
                _link_chains(anc, desc, p, c)
            before[c].add(p)
    return segs, before, anc


def _link_chains(anc: list[set[int]], desc: list[set[int]], p: int, c: int) -> None:
    """Record that chain ``c`` waits for chain ``p``: everything that must finish before ``p``
    (and ``p``) now precedes ``c`` and everything after ``c``."""
    for a in {p, *anc[p]}:
        for d in {c, *desc[c]}:
            desc[a].add(d)
            anc[d].add(a)


def _reduce(before: list[set[int]], anc: list[set[int]]) -> list[set[int]]:
    """``before`` with every chain already reached through another dropped: the direct
    `after` edges."""
    out = []
    for ps in before:
        covered: set[int] = set()
        for p in ps:
            covered |= anc[p]
        out.append(ps - covered)
    return out


def _links(items: list[str], needs: Mapping[str, set[str]], touching: Mapping) -> list[Link]:
    """Each step after the first with the edge that ties it to the step before: ``needs:X``,
    and ``globs:a<>b`` for the glob pair that overlaps (a step always has one of them: a
    chain is a path of the edge set)."""
    links: list[Link] = []
    for n in range(1, len(items)):
        item, prev = items[n], items[n - 1]
        reasons: list[str] = []
        if prev in needs[item]:
            reasons.append(f"needs:{prev}")
        pair = touching.get((prev, item))
        if pair:
            reasons.append(f"globs:{pair[0]}<>{pair[1]}")
        links.append(Link(item, prev, reasons))
    return links


def _est(items: list[str], budget: Budget) -> int | None:
    costs = [budget.cost(i) for i in items]
    return None if any(c is None for c in costs) else sum(c for c in costs if c is not None)
