"""`ddflow tree` is fast on a queue of the real size (DX-tree-command): about 5800 tasks, 1900 bugs.

The cold fold of the log is every command's cost and is not measured here; what `tree` adds is the
scheduler's blocker projection (`plan`) and the tree itself, one pass over the folded state. The
budgets are in Python lines executed (`_work.lines_run`), the same on an idle and a busy host.
"""

from __future__ import annotations

from _work import lines_run, slow_clock

from ddflow.config import Config
from ddflow.core import depstree as DT
from ddflow.core.model import DONE, State
from ddflow.core.records import Bug, Item
from ddflow.core.schedule import plan

PHASES, PER_PHASE, BUGS = 200, 29, 1900  # 5800 tasks
#: Budgets in lines executed per record (item or bug) of the queue. Measured 2026-12-23: at most 29
#: for a view and 543 with the plan, the same per record at 2000, 4000 and 7900 records.
BUDGET_TREE_LINES = 45
BUDGET_WITH_PLAN_LINES = 900
#: Twice the queue may cost twice the lines, and a little: a pass per item would cost four times.
BUDGET_GROWTH = 2.2


def _queue(phases: int = PHASES, bugs: int = BUGS) -> State:
    st = State()
    prev_phase = ""
    for p in range(phases):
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
                state=DONE if p < phases // 2 and t % 2 == 0 else "open",
                tags=[f"wave:{t % 5}"],
            )  # fmt: skip
            last.append(tid)
    tasks = [i for i in st.items if "-T" in i]
    for b in range(bugs):
        bid = f"B{b:05d}"
        st.bugs[bid] = Bug(
            id=bid,
            summary=f"bug {b}",
            severity="high" if b % 7 == 0 else "low",
            fix_task=tasks[b * 3 % len(tasks)],
        )
    return st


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
        spent, tree = lines_run(lambda opts=opts: DT.build(st, status, opts))
        assert tree.rows, label
        each = spent / (len(st.items) + len(st.bugs))
        assert each < BUDGET_TREE_LINES, f"{label}: {each:.1f} lines per record"


def test_the_blocker_projection_plus_the_tree_stays_inside_the_budget():
    cfg, spent = Config(), []
    for phases in (PHASES // 4, PHASES // 2):  # counting is slow: two parts of the real size
        st = _queue(phases, BUGS * phases // PHASES)
        opts = DT.Opts(phase=f"P{phases - 1:03d}")
        lines, tree = lines_run(
            lambda st=st, opts=opts: DT.build(st, DT.statuses(plan(st, cfg, agent="perf")), opts)
        )
        assert tree.rows
        each = lines / (len(st.items) + len(st.bugs))
        assert each < BUDGET_WITH_PLAN_LINES, f"{each:.0f} lines per record at {phases} phases"
        spent.append(lines)
    assert spent[1] < BUDGET_GROWTH * spent[0], f"twice the queue cost {spent[1] / spent[0]:.2f}x"


def test_a_whole_queue_listing_is_bounded_not_proportional_to_the_queue():
    st = _queue()
    status = DT.statuses(plan(st, Config(), agent="perf"))
    tree = DT.build(st, status, DT.Opts(phase="P150", max_rows=10))
    assert len(tree.rows) == 10 and tree.truncated == tree.total - 10 and tree.hint


def test_a_slow_host_does_not_fail_the_budgets(monkeypatch):
    """Bf9c6a254ee: 1.8 s against 1.5 s in a ci gate at load 100, on a tree nobody had changed."""
    slow_clock(monkeypatch)
    test_every_view_builds_in_a_fraction_of_a_second_on_the_real_size()
    test_the_blocker_projection_plus_the_tree_stays_inside_the_budget()
