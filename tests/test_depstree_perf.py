"""`ddflow tree` is fast on a queue of the real size (DX-tree-command): about 5800 tasks, 1900 bugs.

The cold fold of the log is every command's cost and is not measured here; what `tree` adds is the
scheduler's blocker projection (`plan`) and the tree itself, one pass over the folded state.
"""

from __future__ import annotations

import time

from ddflow.config import Config
from ddflow.core import depstree as DT
from ddflow.core.model import DONE, State
from ddflow.core.records import Bug, Item
from ddflow.core.schedule import plan

PHASES, PER_PHASE, BUGS = 200, 29, 1900  # 5800 tasks
#: Budgets in seconds. The tree alone is a few tens of ms; the headroom is for a loaded host.
BUDGET_TREE_S = 0.3
BUDGET_WITH_PLAN_S = 1.5


def _queue() -> State:
    st = State()
    prev_phase = ""
    for p in range(PHASES):
        pid = f"P{p:03d}"
        st.items[pid] = Item(
            id=pid, kind="phase", title=f"phase {p}", needs=[prev_phase] if prev_phase else []
        )
        prev_phase = pid
        last: list[str] = []
        for t in range(PER_PHASE):
            tid = f"{pid}-T{t:02d}"
            needs = last[-2:] if t % 3 else []
            st.items[tid] = Item(
                id=tid, kind="task", title=f"task {p}.{t}", parent=pid, needs=list(needs),
                state=DONE if p < PHASES // 2 and t % 2 == 0 else "open",
                tags=[f"wave:{t % 5}"],
            )  # fmt: skip
            last.append(tid)
    tasks = [i for i in st.items if "-T" in i]
    for b in range(BUGS):
        bid = f"B{b:05d}"
        st.bugs[bid] = Bug(
            id=bid,
            summary=f"bug {b}",
            severity="high" if b % 7 == 0 else "low",
            fix_task=tasks[b * 3 % len(tasks)],
        )
    return st


def _timed(fn) -> tuple[float, object]:
    start = time.monotonic()
    got = fn()
    return time.monotonic() - start, got


def test_every_view_builds_in_a_fraction_of_a_second_on_the_real_size():
    st = _queue()
    assert len(st.items) - PHASES == 5800 and len(st.bugs) == BUGS
    status = DT.statuses(plan(st, Config(), agent="perf"))
    mid = f"P{PHASES // 2:03d}-T10"
    for label, opts in (
        ("phases", DT.Opts()),
        ("phase", DT.Opts(phase="P150")),
        ("up", DT.Opts(item=mid, up=True, depth=6)),
        ("down", DT.Opts(item="P010-T01", down=True, depth=6)),
        ("critical", DT.Opts(critical=True)),
        ("critical item", DT.Opts(item=mid, critical=True)),
    ):
        # best of three: a loaded host stretches one run, the tree's own cost is the least of them
        runs = [_timed(lambda opts=opts: DT.build(st, status, opts)) for _ in range(3)]
        spent, tree = min(runs, key=lambda r: r[0])
        assert tree.rows, label
        assert spent < BUDGET_TREE_S, f"{label}: {spent:.3f} s over {BUDGET_TREE_S} s"


def test_the_blocker_projection_plus_the_tree_stays_inside_the_budget():
    st = _queue()
    spent, tree = _timed(
        lambda: DT.build(st, DT.statuses(plan(st, Config(), agent="perf")), DT.Opts(phase="P150"))
    )
    print(
        f"tree over {len(st.items)} items, {len(st.bugs)} bugs: plan + build {spent * 1000:.0f} ms"
    )
    assert spent < BUDGET_WITH_PLAN_S and tree.rows


def test_a_whole_queue_listing_is_bounded_not_proportional_to_the_queue():
    st = _queue()
    status = DT.statuses(plan(st, Config(), agent="perf"))
    tree = DT.build(st, status, DT.Opts(phase="P150", max_rows=10))
    assert len(tree.rows) == 10 and tree.truncated == tree.total - 10 and tree.hint
