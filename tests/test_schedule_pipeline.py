"""The lane chain builder (`core.schedule._pipeline.chains`, task AD-lane-chain-model).

`co_location_hints` clusters only the READY items, so a dependent that is not ready yet is
invisible to it, and over a real queue it returns one component of 110 items: a hint, not a
lane. `chains` is the offline sequence the operator's rule asks for: items that depend on
each other, or that write the same files, run one after another in the SAME lane, everything
else in parallel lanes. It is pure, deterministic and bounded: a chain is cut at
`chain_max_items` (or the lane's token budget), and two chains never hold overlapping globs
at the same time because the one that must wait carries an `after` edge to the other.
"""

from __future__ import annotations

import itertools
import random

import pytest

from ddflow.config import Config
from ddflow.core.globs import overlap as globs_overlap
from ddflow.core.model import DONE, RUNNING, State
from ddflow.core.model import Item as QItem
from ddflow.core.schedule import Budget, chains


def _it(iid, *, needs=(), globs=None, **kw):
    return QItem(
        id=iid,
        kind=kw.pop("kind", "task"),
        title=iid,
        needs=list(needs),
        globs=[f"own/{iid}.py"] if globs is None else list(globs),
        **kw,
    )


def _state(*items):
    st = State()
    for it in items:
        st.items[it.id] = it
    return st


def _ids(plan):
    return [c.items for c in plan.chains]


# -- (a) a dependency chain and an unrelated item -------------------------------------------


def test_a_dependency_chain_is_one_ordered_chain_and_an_unrelated_item_its_own():
    st = _state(_it("A", needs=["B"]), _it("B", needs=["C"]), _it("C"), _it("D"))
    plan = chains(st, Config())
    assert _ids(plan) == [["C", "B", "A"], ["D"]]
    assert plan.chains[0].after == [] and plan.chains[1].after == []
    # each consecutive pair names why it is sequential
    assert [(ln.item, ln.after, ln.reasons) for ln in plan.chains[0].links] == [
        ("B", "C", ["needs:C"]),
        ("A", "B", ["needs:B"]),
    ]


def test_direct_glob_overlap_makes_two_items_sequential_in_one_chain():
    st = _state(_it("X", globs=["src/a.py"]), _it("Y", globs=["src/**"]), _it("Z", globs=["doc/z"]))
    plan = chains(st, Config())
    assert _ids(plan) == [["X", "Y"], ["Z"]]
    (link,) = plan.chains[0].links
    assert link.reasons == ["globs:src/a.py<>src/**"]


# -- (b) the cut ----------------------------------------------------------------------------


def _hub(n):
    return [_it(f"H{i:02d}", globs=["hub/**", f"own/{i}.py"]) for i in range(n)]


def test_twenty_items_chained_by_a_hub_glob_are_cut_at_the_default_six():
    plan = chains(_state(*_hub(20)), Config())
    assert max(len(c.items) for c in plan.chains) == 6, _ids(plan)
    assert [len(c.items) for c in plan.chains] == [6, 6, 6, 2]
    # every member is placed exactly once
    assert sorted(i for c in plan.chains for i in c.items) == sorted(f"H{i:02d}" for i in range(20))
    # the cut chains wait on each other, one after the next
    assert [c.after for c in plan.chains] == [[], ["c1"], ["c2"], ["c3"]]


def test_the_cut_is_the_budget_not_a_constant():
    plan = chains(_state(*_hub(20)), Config(), budget=Budget(max_items=4))
    assert [len(c.items) for c in plan.chains] == [4, 4, 4, 4, 4]
    plan = chains(_state(*_hub(5)), Config(), budget=Budget(max_items=1))
    assert [len(c.items) for c in plan.chains] == [1] * 5
    with pytest.raises(ValueError):
        Budget(max_items=0)


def test_two_chains_with_overlapping_globs_are_always_ordered():
    st = _state(*_hub(20), _it("P", globs=["own/3.py"]), _it("Q", globs=["zzz/q.py"]))
    plan = chains(st, Config())
    by_id = {c.id: c for c in plan.chains}
    up = {}

    def ancestors(cid):
        if cid not in up:
            up[cid] = set(by_id[cid].after).union(*(ancestors(a) for a in by_id[cid].after))
        return up[cid]

    items = {i.id: i for i in st.items.values()}
    for a, b in itertools.combinations(plan.chains, 2):
        touching = any(
            globs_overlap(g, h)
            for x in a.items
            for y in b.items
            for g in items[x].globs
            for h in items[y].globs
        )
        if touching:
            assert a.id in ancestors(b.id) or b.id in ancestors(a.id), (a.items, b.items)


def test_a_token_budget_cuts_a_chain_and_an_unknown_estimate_is_not_unlimited():
    st = _state(_it("A", needs=["B"]), _it("B", needs=["C"]), _it("C"))
    est = {"A": 40, "B": 40, "C": 40}
    plan = chains(st, Config(), budget=Budget(max_est_tokens=100, est_tokens=est))
    assert _ids(plan) == [["C", "B"], ["A"]]
    assert plan.chains[0].est_tokens == 80 and plan.chains[1].after == ["c1"]
    # a budget is set and nothing estimates the items: each stands alone, none is free
    plan = chains(st, Config(), budget=Budget(max_est_tokens=100))
    assert _ids(plan) == [["C"], ["B"], ["A"]]
    # unset (0) is the default: no token cut at all
    assert _ids(chains(st, Config())) == [["C", "B", "A"]]


# -- (c) not ready, not forgotten -----------------------------------------------------------


def test_an_item_whose_dependency_is_open_but_not_ready_follows_it_in_the_chain():
    st = _state(_it("X"), _it("Y", needs=["X"]))
    plan = chains(st, Config(), ready={"X"})
    assert _ids(plan) == [["X", "Y"]]
    assert plan.chains[0].startable is True


def test_a_dependency_outside_the_scope_that_is_open_is_a_wait_not_a_chain_member():
    st = _state(_it("R", state=RUNNING), _it("Y", needs=["R"]), _it("Z"), _it("W", needs=["Q"]))
    plan = chains(st, Config())
    assert _ids(plan) == [["W"], ["Y"], ["Z"]]  # R runs in another lane; Q is unknown
    waits = {c.items[0]: c.waits_on for c in plan.chains}
    assert waits == {"W": ["Q"], "Y": ["R"], "Z": []}
    assert [c.startable for c in plan.chains] == [False, False, True]


def test_a_phase_dependency_expands_to_the_open_tasks_below_it():
    p1 = QItem(id="P1", kind="phase", title="p1")
    t1 = _it("P1.T1", parent="P1")
    t2 = _it("P1.T2", parent="P1")
    p2 = QItem(id="P2", kind="phase", title="p2", needs=["P1"])
    u = _it("P2.U", parent="P2")
    plan = chains(_state(p1, t1, t2, p2, u), Config())
    # P2.U inherits P2's dependency on P1: it follows both open tasks below P1, in one lane
    # (the later task is its predecessor in the chain; the other task's chain comes first)
    assert _ids(plan) == [["P1.T1"], ["P1.T2", "P2.U"]]
    assert plan.chains[1].links[0].reasons == ["needs:P1.T2"]
    assert plan.chains[1].after == ["c1"] and plan.chains[1].waits_on == []


# -- what the order and the edges are -------------------------------------------------------


def test_finished_work_is_no_edge_and_a_cycle_is_reported_not_chained():
    st = _state(
        _it("D0", state=DONE),
        _it("A", needs=["D0"]),
        _it("C1", needs=["C2"]),
        _it("C2", needs=["C1"]),
    )
    plan = chains(st, Config())
    assert _ids(plan) == [["A"]]
    assert [sorted(set(c)) for c in plan.cycles] == [["C1", "C2"]]


def test_order_is_wave_then_bugs_first_then_priority_then_id():
    st = _state(
        _it("w1", globs=["s/**"], priority=1),
        _it("lo", globs=["s/a"], priority=50),
        _it("hi", globs=["s/b"], priority=5),
        _it("bug", globs=["s/c"], priority=90, tags=["bugfix"]),
        _it("dep", globs=["s/d"], needs=["w1"], priority=0),
    )
    plan = chains(st, Config())
    # `hi` extends the hub's chain; `lo` and `dep` only follow the hub: each its own lane after it
    assert _ids(plan) == [["bug", "w1", "hi"], ["lo"], ["dep"]]
    assert [c.after for c in plan.chains] == [[], ["c1"], ["c1"]]


def test_shared_globs_and_chain_exclude_globs_make_no_edge():
    cfg = Config()
    cfg.lease.shared_globs = ["CHANGELOG.md"]
    st = _state(
        _it("A", globs=["CHANGELOG.md", "a.py"]),
        _it("B", globs=["CHANGELOG.md", "b.py"]),
        _it("C", globs=["docs/x.md"]),
        _it("D", globs=["docs/y.md"]),
    )
    assert _ids(chains(st, cfg)) == [["A"], ["B"], ["C"], ["D"]]
    assert _ids(chains(st, cfg, budget=Budget(exclude_globs=("docs/**",)))) == [
        ["A"],
        ["B"],
        ["C"],
        ["D"],
    ]
    # without the exclusion `docs/**` would overlap the two docs items
    st = _state(_it("C", globs=["docs/**"]), _it("D", globs=["docs/y.md"]))
    assert _ids(chains(st, cfg)) == [["C", "D"]]
    assert _ids(chains(st, cfg, budget=Budget(exclude_globs=("docs/**",)))) == [["C"], ["D"]]


def test_the_answer_does_not_depend_on_the_order_items_were_added():
    items = [
        _it("A", needs=["B"]),
        _it("B", needs=["C"]),
        _it("C", globs=["m/**"]),
        _it("D", globs=["m/d"]),
        *_hub(9),
        _it("E"),
    ]
    want = chains(_state(*items), Config()).as_dict()
    rng = random.Random(7)
    for _ in range(5):
        rng.shuffle(items)
        assert chains(_state(*items), Config()).as_dict() == want


def test_scope_limits_the_items_and_removed_or_running_items_are_never_chained():
    gone = _it("G")
    gone.removed = True
    st = _state(_it("A"), _it("B"), gone, _it("R", state=RUNNING))
    assert _ids(chains(st, Config())) == [["A"], ["B"]]
    assert _ids(chains(st, Config(), scope={"B"})) == [["B"]]


def test_the_wire_form_is_plain_data():
    plan = chains(_state(_it("A", needs=["B"]), _it("B")), Config(), ready={"B"})
    d = plan.as_dict()
    assert d["max_items"] == 6 and d["max_est_tokens"] == 0
    (c,) = d["chains"]
    assert c["id"] == "c1" and c["items"] == ["B", "A"] and c["startable"] is True
    assert c["links"] == [{"item": "A", "after": "B", "reasons": ["needs:B"]}]


def test_the_budget_comes_from_the_lanes_knobs():
    cfg = Config()
    assert (cfg.lanes.chain_max_items, cfg.lanes.chain_max_est_tokens) == (6, 0)
    assert cfg.lanes.chain_exclude_globs == []
    cfg.lanes.chain_max_items = 3
    cfg.lanes.chain_exclude_globs = ["docs/**"]
    b = Budget.from_config(cfg)
    assert (b.max_items, b.max_est_tokens, b.exclude_globs) == (3, 0, ("docs/**",))
    assert [len(c.items) for c in chains(_state(*_hub(8)), cfg).chains] == [3, 3, 2]


def test_the_anchor_index_finds_exactly_the_pairs_a_full_comparison_does():
    from ddflow.core.schedule import _pipeline as P

    rng = random.Random(3)
    parts = ["src", "src/a", "src/a/b.py", "tests", "docs/x.md", "*.py", "src/*", "s?c/a", "[ab]/x"]
    pool = [p + s for p in parts for s in ("", "/**", "/*.py", "x", "*") if rng.random() < 0.8]
    items = [_it(f"I{n:02d}", globs=rng.sample(pool, rng.randint(1, 3))) for n in range(40)]
    st = _state(*items)
    order = sorted(st.items)
    got = P._overlaps(st.items, order, [])
    want = {
        (u, v)
        for n, u in enumerate(order)
        for v in order[n + 1 :]
        if any(globs_overlap(g, h) for g in st.items[u].globs for h in st.items[v].globs)
    }
    assert set(got) == want


def test_chain_scope_is_the_seeds_and_what_waits_behind_them():
    from ddflow.core.schedule import chain_scope

    st = _state(
        _it("R"),
        _it("D1", needs=["R"]),
        _it("D2", needs=["D1"]),
        _it("U"),
        _it("V", needs=["U"]),
        _it("Z", globs=["own/R.py"]),
    )
    assert chain_scope(st, Config(), ["R"]) == {"R", "D1", "D2"}
    assert chain_scope(st, Config(), []) == set()
    # chained over that scope, the three are one lane and the rest is not mentioned
    plan = chains(st, Config(), scope=chain_scope(st, Config(), ["R"]), ready={"R"})
    assert _ids(plan) == [["R", "D1", "D2"]]


def test_independent_dependents_of_one_item_run_in_parallel_lanes_after_it():
    st = _state(_it("R"), _it("D1", needs=["R"]), _it("D2", needs=["R"]), _it("D3", needs=["R"]))
    plan = chains(st, Config(), ready={"R"})
    assert _ids(plan) == [["R", "D1"], ["D2"], ["D3"]]
    assert [c.after for c in plan.chains] == [[], ["c1"], ["c1"]]
    assert [c.startable for c in plan.chains] == [True, False, False]


def test_every_step_of_a_chain_has_a_direct_reason():
    st = _state(*_hub(15), _it("A", needs=["B"]), _it("B"), _it("E", globs=["hub/e"]))
    for c in chains(st, Config()).chains:
        assert len(c.links) == len(c.items) - 1
        assert all(ln.reasons for ln in c.links), c.as_dict()


def test_the_chain_graph_has_no_cycle_even_when_two_chains_feed_each_other():
    # a1 -> a2 and b1 -> b2 are the natural chains, but a1 -> b2 and b1 -> a2 would make
    # each chain wait for the other
    st = _state(
        _it("a1", globs=["x/a1"]),
        _it("b1", globs=["x/b1"]),
        _it("a2", needs=["a1", "b1"]),
        _it("b2", needs=["a1", "b1"]),
    )
    plan = chains(st, Config())
    by_id = {c.id: c for c in plan.chains}

    def reach(cid, seen=()):
        for a in by_id[cid].after:
            assert a not in seen and a != cid
            reach(a, (*seen, cid))

    for c in plan.chains:
        reach(c.id)
    assert sorted(i for c in plan.chains for i in c.items) == ["a1", "a2", "b1", "b2"]


def test_the_builders_default_cut_is_the_knobs_default():
    assert Budget().max_items == Config().lanes.chain_max_items == 6


def test_chains_are_numbered_so_that_every_after_names_a_lower_number():
    # v needs `a` (so it extends a's chain) and only overlaps `b` (so it waits for b's chain):
    # a's chain, created first, ends up AFTER b's; the numbering puts b's chain first.
    st = _state(
        _it("a", globs=["x/a"]),
        _it("b", globs=["y/b"]),
        _it("v", needs=["a"], globs=["y/**"]),
    )
    plan = chains(st, Config())
    assert _ids(plan) == [["b"], ["a", "v"]]
    assert [c.after for c in plan.chains] == [[], ["c1"]]
    first = plan.as_dict(limit=1)
    assert [c["id"] for c in first["chains"]] == ["c1"] and first["chains_total"] == 2


@pytest.mark.parametrize("seed", range(12))
def test_random_queues_keep_every_invariant(seed):
    """Random dependency graphs with overlapping globs: each item in exactly one chain, no chain
    over the cut, a reason on every step, `after` naming lower numbers only, and every
    dependency or overlap between two items ordered (same chain earlier, or an ancestor chain)."""
    rng = random.Random(seed)
    names = [f"T{n:02d}" for n in range(rng.randint(8, 40))]
    pool = ["a/**", "a/b", "a/b/c", "d/e", "d/**", "f", "g/h/**", "g/h/i", "*.md", "z/z"]
    items = []
    for n, name in enumerate(names):
        earlier = names[:n]
        needs = rng.sample(earlier, min(len(earlier), rng.randint(0, 3))) if earlier else []
        items.append(
            _it(
                name,
                needs=needs,
                globs=rng.sample(pool, rng.randint(0, 2)),
                priority=rng.choice([10, 50, 100]),
            )
        )
    st = _state(*items)
    cap = rng.choice([1, 2, 3, 6])
    plan = chains(st, Config(), budget=Budget(max_items=cap))
    by_id = {c.id: c for c in plan.chains}
    order = [i for c in plan.chains for i in c.items]
    assert sorted(order) == sorted(names)
    chain_of = {i: c for c in plan.chains for i in c.items}
    anc: dict[str, set[str]] = {}

    def ancestors(cid):
        if cid not in anc:
            anc[cid] = set()
            for a in by_id[cid].after:
                assert int(a[1:]) < int(cid[1:]), (cid, a)
                anc[cid] |= {a} | ancestors(a)
        return anc[cid]

    for c in plan.chains:
        assert 1 <= len(c.items) <= cap
        assert all(ln.reasons for ln in c.links)
        ancestors(c.id)
    cut = {i.id: i for i in items}

    def before(u, v):
        cu, cv = chain_of[u], chain_of[v]
        if cu.id == cv.id:
            return cu.items.index(u) < cu.items.index(v)
        return cu.id in ancestors(cv.id)

    for u in items:
        for d in u.needs:
            assert before(d, u.id), (d, u.id)
    for a, b in itertools.combinations(items, 2):
        if any(globs_overlap(g, h) for g in a.globs for h in b.globs):
            assert before(a.id, b.id) or before(b.id, a.id), (a.id, b.id)
    assert cut  # (every item was a candidate)
