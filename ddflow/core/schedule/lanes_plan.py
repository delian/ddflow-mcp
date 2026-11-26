"""Conflict-free lane planning over the ready set (NX-next-lanes): `ddflow next --related ITEM`,
`--independent-of ITEM[,ITEM]` and `--lanes N [--per-lane K]`.

One engine, three views, all read only:

* **related** -- the items a lane holding ITEM should do next, in sequence: those with a
  dependency path to or from ITEM (open needs, inherited ones too) and those whose globs overlap
  ITEM's.
* **independent_of** -- the ready items a NEW parallel lane can take: no dependency path to or
  from any target, no glob overlap with one, and none with another agent's live lease.
* **plan_lanes** -- the ready set (the caller's pool, in the optimizer's order) plus the open
  items that wait only on it, partitioned into N lanes of up to K items. Items linked by needs
  or by overlapping globs form one group and go to ONE lane, in dependency order; groups go, in
  the order of their best-ranked item, to the least-loaded lane with room. A group longer than
  the room left is cut, its tail ``deferred`` behind that lane (never spread to another lane,
  which would put two lanes on one file).

Hub files never join two items: `[lease] shared_globs` (the pins, regenerated and never leased)
and `[next] shared_ok_globs` (hot files that are leased as usual but must not decide placement).
Balancing reads `[next] size_weights` for a `size:<label>` tag and `[next] unsized_weight`. An item overlapping a live lease of another
agent is excluded and named (`admission.glob_conflict`, the rule `claim` refuses by).

Pure: it reads the state, the config and the arguments it is given; no clock, no I/O.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Collection, Mapping, Sequence
from typing import Any

from ...config import Config
from ..admission import conflicts, glob_conflict, shared_globs
from ..model import OPEN, Item, Lease, State
from ._pipeline import _deps, _overlaps

_SIZE_TAG = "size:"


def size_of(cfg: Config, tags: Sequence[str]) -> int:
    """The balancing weight of an item: its `size:<label>` tag in `[next] size_weights`
    (labels case-insensitive), else `[next] unsized_weight`."""
    weights = {k.strip().upper(): w for k, w in cfg.next.size_weights.items()}
    for t in tags:
        if t.startswith(_SIZE_TAG):
            w = weights.get(t[len(_SIZE_TAG) :].strip().upper())
            if w is not None:
                return w
    return cfg.next.unsized_weight


def hub_globs(cfg: Config) -> list[str]:
    """The globs that never join two items: `[lease] shared_globs` (and the other shared
    lists) plus `[next] shared_ok_globs`."""
    return [*shared_globs(cfg), *cfg.next.shared_ok_globs]


def _bounded(rows: list, limit: int) -> list:
    return rows[:limit] if limit else rows


# -- the dependency graph -------------------------------------------------------------------


def _open_work(state: State) -> dict[str, Item]:
    """Every live work item not yet finished: the nodes a dependency path may run through."""
    return {i.id: i for i in state.live_items() if i.is_work and not i.terminal}


def _dep_graph(state: State, cfg: Config) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    """``(needs, needed_by)`` over the open work items: the open items each waits on (a phase
    or umbrella dependency standing for its open work items), and the reverse."""
    nodes = _open_work(state)
    ids = set(nodes)
    needs = {i: _deps(state, cfg, it, ids)["in"] for i, it in sorted(nodes.items())}
    needed_by: dict[str, list[str]] = {i: [] for i in needs}
    for i, ds in needs.items():
        for d in ds:
            needed_by.setdefault(d, []).append(i)
    return needs, needed_by


def _reach(start: str, edges: Mapping[str, list[str]]) -> dict[str, str]:
    """Breadth-first from ``start``: every node reached -> the node it was reached from."""
    parent: dict[str, str] = {}
    todo = deque([start])
    while todo:
        n = todo.popleft()
        for m in sorted(edges.get(n, ())):
            if m != start and m not in parent:
                parent[m] = n
                todo.append(m)
    return parent


def _via(node: str, parent: Mapping[str, str], start: str) -> str:
    """The intermediate nodes between ``node`` and ``start``, nearest to ``node`` first."""
    hops: list[str] = []
    n = parent[node]
    while n != start:
        hops.append(n)
        n = parent[n]
    return f" via {', '.join(hops)}" if hops else ""


def _dep_relation(iid: str, target: str, after: dict[str, str], before: dict[str, str]) -> str:
    """``needs:T`` (``iid`` waits on ``target``), ``needed_by:T``, or "" when no path."""
    if iid in after:
        return f"needs:{target}{_via(iid, after, target)}"
    if iid in before:
        return f"needed_by:{target}{_via(iid, before, target)}"
    return ""


def _glob_pairs(state: State, a: str, b: str, hub: list[str]) -> list[tuple[str, str]]:
    ia, ib = state.items.get(a), state.items.get(b)
    if ia is None or ib is None:
        return []
    return conflicts(list(ia.globs), list(ib.globs), hub)


def _lease_clash(state: State, cfg: Config, it: Item, live: Mapping[str, Lease], agent: str):
    """``(why, holder_item)`` when another agent's live lease holds ``it``'s files, else None."""
    clash = glob_conflict(state, cfg, it, list(it.globs), agent, against="live", live=dict(live))
    if clash is None:
        return None
    holder = clash.lease.holder if clash.lease is not None else "?"
    why = f"globs overlap {clash.item} leased by {holder} ({clash.pair[0]} vs {clash.pair[1]})"
    return why, clash.item


# -- related --------------------------------------------------------------------------------


_STATUS_RANK = {"ready": 0, "held": 1}


def related(
    state: State,
    cfg: Config,
    item: str,
    pool: Sequence[str],
    status: Mapping[str, str],
    *,
    limit: int = 0,
) -> dict[str, Any]:
    """The items of ``pool`` with a dependency path to or from ``item``, or a glob overlap with
    it, ready first (then cap-held, then blocked), each in ``pool``'s (optimizer) order.
    Raises KeyError for an ``item`` the state does not hold."""
    if item not in state.items:
        raise KeyError(item)
    needs, needed_by = _dep_graph(state, cfg)
    after = _reach(item, needed_by)  # the items that wait on `item`
    before = _reach(item, needs)  # the items `item` waits on
    hub = hub_globs(cfg)
    rows = []
    for pos, iid in enumerate(dict.fromkeys(pool)):
        it = state.items.get(iid)
        if iid == item or it is None:
            continue
        rel = [r for r in [_dep_relation(iid, item, after, before)] if r]
        rel += [f"globs:{a}<>{b}" for a, b in _glob_pairs(state, iid, item, hub)]
        if rel:
            st = status.get(iid, "ready")
            rows.append(((_STATUS_RANK.get(st, 2), pos), _row(it, st, rel)))
    rows.sort(key=lambda r: r[0])
    out = [r for _k, r in rows]
    return {"item": item, "rows": _bounded(out, limit), "rows_total": len(out)}


def _row(it: Item, status: str, relation: list[str]) -> dict[str, Any]:
    return {"id": it.id, "title": it.title, "status": status, "relation": relation}


# -- independent_of -------------------------------------------------------------------------


def independent_of(
    state: State,
    cfg: Config,
    targets: Sequence[str],
    pool: Sequence[str],
    *,
    live: Mapping[str, Lease],
    agent: str = "",
    limit: int = 0,
) -> dict[str, Any]:
    """The items of ``pool`` (in its order) with no dependency path to or from any of
    ``targets``, no glob overlap with one, and no overlap with another agent's live lease; the
    rest under ``excluded``, each with the first reason found."""
    needs, needed_by = _dep_graph(state, cfg)
    hub = hub_globs(cfg)
    reach = {t: (_reach(t, needed_by), _reach(t, needs)) for t in targets}
    rows: list[dict[str, Any]] = []
    excluded: list[dict[str, Any]] = []
    for iid in dict.fromkeys(pool):
        it = state.items.get(iid)
        if it is None or iid in reach:
            continue
        why, waiting = _why_dependent(state, iid, reach, hub)
        if not why and (clash := _lease_clash(state, cfg, it, live, agent)):
            why, waiting = clash[0], [clash[1]]
        if why:
            excluded.append({"id": iid, "why": why, "waiting_on": waiting})
        else:
            rows.append({"id": iid, "title": it.title})
    return {
        "targets": list(targets),
        "rows": _bounded(rows, limit),
        "rows_total": len(rows),
        "excluded": _bounded(excluded, limit),
        "excluded_total": len(excluded),
    }


def _why_dependent(state, iid, reach, hub) -> tuple[str, list[str]]:
    for t, (after, before) in reach.items():
        if iid in after:
            return f"dependency: {iid} needs {t}{_via(iid, after, t)}", [t]
        if iid in before:
            return f"dependency: {t} needs {iid}{_via(iid, before, t)}", [t]
        pairs = _glob_pairs(state, iid, t, hub)
        if pairs:
            return f"globs overlap {t} ({pairs[0][0]} vs {pairs[0][1]})", [t]
    return "", []


# -- plan_lanes -----------------------------------------------------------------------------


def plan_lanes(
    state: State,
    cfg: Config,
    pool: Sequence[str],
    *,
    lanes: int,
    per_lane: int,
    live: Mapping[str, Lease],
    agent: str = "",
    within: Collection[str] | None = None,
    limit: int = 0,
) -> dict[str, Any]:
    """Partition ``pool`` (ready items, best first) and the open items that wait only on it
    into ``lanes`` conflict-free lanes of at most ``per_lane`` items. ``within`` limits the
    followers looked at (the caller's phase/tag slice; ``None``: all open work)."""
    if lanes < 1 or per_lane < 1:
        raise ValueError(f"lanes and per_lane must be at least 1, not {lanes!r}, {per_lane!r}")
    excluded: list[dict[str, Any]] = []
    order: list[str] = []
    for iid in dict.fromkeys(pool):
        it = state.items.get(iid)
        if it is None:
            continue
        if clash := _lease_clash(state, cfg, it, live, agent):
            excluded.append({"id": iid, "why": clash[0], "waiting_on": [clash[1]]})
        else:
            order.append(iid)
    ready = set(order)
    followers, dropped, needs = _followers(state, cfg, ready, live, agent, within)
    excluded += dropped
    order += followers
    rank = {i: n for n, i in enumerate(order)}
    cand = {i: state.items[i] for i in order}
    touching = _overlaps(cand, order, hub_globs(cfg))
    groups = _groups(order, needs, touching)
    plan = _assign(groups, cand, lanes, per_lane, cfg)
    out_lanes = []
    for name, members in plan["lanes"]:
        items = []
        for gi, ids in enumerate(members, start=1):
            for iid in ids:
                why = [f"needs:{d}" for d in sorted(needs.get(iid, ()), key=rank.__getitem__)]
                why += [
                    f"globs:{p[0]}<>{p[1]}"
                    for (u, v), p in sorted(touching.items(), key=lambda kv: rank[kv[0][0]])
                    if v == iid and u in ids
                ]
                items.append(
                    {
                        "id": iid,
                        "title": cand[iid].title,
                        "ready": iid in ready,
                        "group": gi,
                        "why": why,
                    }
                )
        out_lanes.append(
            {
                "lane": name,
                "first": items[0]["id"] if items else "",
                "load": sum(size_of(cfg, cand[r["id"]].tags) for r in items),
                "items": items,
            }
        )
    deferred, unplaced = plan["deferred"], plan["unplaced"]
    return {
        "lanes": out_lanes,
        "per_lane": per_lane,
        "excluded": _bounded(excluded, limit),
        "excluded_total": len(excluded),
        "deferred": _bounded(deferred, limit),
        "deferred_total": len(deferred),
        "unplaced": _bounded(unplaced, limit),
        "unplaced_total": len(unplaced),
    }


def _followers(state, cfg, ready: set[str], live, agent, within):
    """The open items that wait ONLY on the ready set or on each other (at least one such
    wait), found round by round; each round ordered by priority then id, so a follower always
    ranks after what it needs. Also the ones a live lease holds (excluded, named), and the
    in-plan dependencies of every placed item."""
    cand = {
        i: it
        for i, it in _open_work(state).items()
        if it.state == OPEN and i not in ready and (within is None or i in within)
    }
    ids = ready | set(cand)
    deps = {i: _deps(state, cfg, it, ids) for i, it in cand.items()}
    placed = set(ready)
    order: list[str] = []
    dropped: list[dict[str, Any]] = []
    gone: set[str] = set()
    for _round in range(len(cand) + 1):  # bounded: each round places one item or stops
        fresh = sorted(
            (
                i
                for i in cand
                if i not in placed
                and i not in gone
                and not deps[i]["out"]
                and deps[i]["in"]
                and set(deps[i]["in"]) <= placed
            ),
            key=lambda i: (cand[i].priority, i),
        )
        if not fresh:
            break
        for i in fresh:
            if clash := _lease_clash(state, cfg, cand[i], live, agent):
                dropped.append({"id": i, "why": clash[0], "waiting_on": [clash[1]]})
                gone.add(i)
                continue
            placed.add(i)
            order.append(i)
    needs = {i: list(deps[i]["in"]) for i in order}
    return order, dropped, needs


def _groups(order, needs, touching) -> list[list[str]]:
    """The connected components of the needs and overlap edges, each in rank order (a
    topological order: every edge points from a lower rank to a higher one), the groups in
    the order of their best-ranked item."""
    parent = {i: i for i in order}
    pos = {i: n for n, i in enumerate(order)}

    def find(x: str) -> str:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: str, b: str) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[max(ra, rb, key=pos.__getitem__)] = min(ra, rb, key=pos.__getitem__)

    for i, ds in needs.items():
        for d in ds:
            if d in parent:
                union(d, i)
    for u, v in touching:
        union(u, v)
    groups: dict[str, list[str]] = {}
    for i in order:
        groups.setdefault(find(i), []).append(i)
    return list(groups.values())


def _assign(groups, cand, lanes: int, per_lane: int, cfg: Config) -> dict[str, Any]:
    """Each group, best first, to the least-loaded lane that can hold it whole (ties: the lower
    lane); when none can, to the lane with the most room, the group cut there and its tail
    deferred behind that lane."""
    names = [f"L{n + 1}" for n in range(lanes)]
    held: dict[str, list[list[str]]] = {n: [] for n in names}
    count = dict.fromkeys(names, 0)
    load = dict.fromkeys(names, 0)
    deferred: list[dict[str, Any]] = []
    unplaced: list[str] = []
    for g in groups:
        room = [n for n in names if count[n] < per_lane]
        if not room:
            unplaced.extend(g)
            continue
        # A lane that holds the whole group first (least loaded among them), else the one with
        # the most room: never cut a group a lane could have taken whole.
        whole = [n for n in room if per_lane - count[n] >= len(g)]
        pick = whole or room
        lane = min(pick, key=lambda n: (0 if whole else count[n], load[n], names.index(n)))
        take = g[: per_lane - count[lane]]
        held[lane].append(take)
        count[lane] += len(take)
        load[lane] += sum(size_of(cfg, cand[i].tags) for i in take)
        deferred += [
            {"id": i, "lane": lane, "why": f"same cluster as {lane}; after it"}
            for i in g[len(take) :]
        ]
    return {"lanes": [(n, held[n]) for n in names], "deferred": deferred, "unplaced": unplaced}
