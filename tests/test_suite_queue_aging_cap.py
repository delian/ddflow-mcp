"""B726e5a138c / Bfba63e012d: a waiter slipped back in the suite queue and gave up UNAVAILABLE
on every attempt.

Shorter or higher-class tickets go first by design, and the aging bound (`max_wait_factor` x
the ticket's own predicted cost) is what stops that from starving anyone. But for a full
suite that bound is hours (3 x 25-57 min), while the waiter gives up after `[ci].suite_wait_s`
(30 min): the bound was unreachable, so a long run behind a stream of short ones always timed
out. The aging bound is now capped below the wait budget, so a waiter is aged to the head
while it still has time to take the slot.
"""

from __future__ import annotations

from ddflow.services import suitequeue as SQ

FACTOR, SHARE, DEFAULT = 3.0, 1.0, 600.0
FULL_SUITE = 1500.0  # 25 min, a measured full run
SHORT = 300.0  # 5 min, a selected run


def _line(waited_long: float) -> list[SQ.Waiting]:
    return [
        SQ.Waiting("long", "item", FULL_SUITE, "sh-1", waited_long),
        SQ.Waiting("short-a", "item", SHORT, "aa-B", 30.0),
        SQ.Waiting("short-b", "item", SHORT, "nx-1", 10.0),
    ]


def test_without_a_cap_a_long_run_behind_short_ones_is_never_aged_in_time():
    """The pre-fix behaviour, with no cap (`overdue_cap_s` = inf, no per-ticket cap): 20 minutes
    in, a full suite still ranks behind every new short run, because aging needs 75 minutes."""
    got = SQ.order(
        _line(1200.0),
        max_wait_factor=FACTOR,
        agent_share=SHARE,
        default_cost_s=DEFAULT,
        overdue_cap_s=float("inf"),
    )
    assert got[0].name != "long"


def test_a_waiter_is_aged_to_the_head_before_its_wait_budget_runs_out():
    wait_budget = 1800.0  # [ci].suite_wait_s
    cap = SQ.overdue_cap(wait_budget, 0.5)
    assert 0 < cap < wait_budget
    got = SQ.order(
        _line(cap + 1),
        max_wait_factor=FACTOR,
        agent_share=SHARE,
        default_cost_s=DEFAULT,
        overdue_cap_s=cap,
    )
    assert got[0].name == "long", [w.name for w in got]


def test_the_cap_never_lengthens_a_shorter_bound():
    """A short run's own aging bound (3 x 5 min = 900 s) stays in force under a LARGER cap:
    at 901 s it is overdue and beats a red-main run (a higher class) that would otherwise win.
    Were the cap to replace its own bound, the red-main run would go first."""
    cap = SQ.overdue_cap(3000.0, 0.5)  # 1500 s, above the short run's own 900 s bound
    assert cap > 3 * SHORT
    short = SQ.Waiting("short", "item", SHORT, "x", 3 * SHORT + 1)
    red = SQ.Waiting("red", "red_main", SHORT, "y", 0.0)
    got = SQ.order([red, short], max_wait_factor=FACTOR, agent_share=SHARE,
                   default_cost_s=DEFAULT, overdue_cap_s=cap)  # fmt: skip
    assert got[0].name == "short"


def test_overdue_waiters_go_oldest_first():
    cap = SQ.overdue_cap(1800.0, 0.5)
    a = SQ.Waiting("a", "item", FULL_SUITE, "p", cap + 500)
    b = SQ.Waiting("b", "item", FULL_SUITE, "q", cap + 10)
    got = SQ.order([b, a], max_wait_factor=FACTOR, agent_share=SHARE, default_cost_s=DEFAULT,
                   overdue_cap_s=cap)  # fmt: skip
    assert [w.name for w in got] == ["a", "b"]


def test_the_lock_takes_each_tickets_cap_from_its_note_not_the_observer(tmp_path):
    """Every waiter must agree on who is overdue: the cap is the one the TICKET recorded
    (147 s here), never derived from the observing process's budget, share or default cost."""
    from types import SimpleNamespace

    from ddflow.services import suitelock as SL

    now_ns = int(SL.CLOCK.wall() * 1e9)
    name = f"{now_ns - int(10 * 1e9)}-sh-1.t"
    SQ.write_note(tmp_path / name, "item", FULL_SUITE, "sh-1", 147.0)
    for budget, share, cost in ((60, 0.2, 600.0), (1800, 0.5, 900.0), (7200, 0.9, 30.0)):
        cfg = SimpleNamespace(
            suites=SimpleNamespace(
                max_wait_factor=3.0, agent_share=0.5, default_cost_s=cost, overdue_share=share
            ),
            ci=SimpleNamespace(suite_wait_s=budget),
        )
        (w,) = SL._ordered(cfg, tmp_path, [name])
        assert w.cap_s == 147.0, (budget, share, cost, w.cap_s)


def test_a_note_without_a_cap_is_judged_by_the_readers_configured_cap(tmp_path):
    """Finding 8: an older or unreadable note still gets a cap, never an unbounded wait."""
    from types import SimpleNamespace

    from ddflow.services import suitelock as SL

    now_ns = int(SL.CLOCK.wall() * 1e9)
    name = f"{now_ns - int(10 * 1e9)}-old.t"
    (tmp_path / name).write_text("")  # no note at all
    cfg = SimpleNamespace(  # a non-default reader: 600 s budget, share 0.3, 900 s default cost
        suites=SimpleNamespace(
            max_wait_factor=3.0, agent_share=0.5, default_cost_s=900.0, overdue_share=0.3
        ),
        ci=SimpleNamespace(suite_wait_s=600),
    )
    (w,) = SL._ordered(cfg, tmp_path, [name])
    assert w.cap_s == 180.0  # 0.3 x the 600 s budget (not 0.3 x the 900 s cost), this reader's


def test_regression_a_long_waiter_behind_short_arrivals_reaches_the_head_in_time(tmp_path):
    """The incident end to end through the lock's own ordering, with the shipped defaults:
    a full suite that has waited 17 minutes is first, ahead of short runs that just arrived,
    so it takes the slot before its 30-minute wait runs out."""
    from ddflow.config import Config
    from ddflow.services import suitelock as SL

    cfg = Config()
    now_ns = int(SL.CLOCK.wall() * 1e9)
    tickets = {
        f"{now_ns - int(1020 * 1e9)}-sh-1.t": ("item", FULL_SUITE, "sh-1"),
        f"{now_ns - int(20 * 1e9)}-aa-B.t": ("item", SHORT, "aa-B"),
        f"{now_ns - int(5 * 1e9)}-nx-1.t": ("item", SHORT, "nx-1"),
    }
    for name, (klass, cost, agent) in tickets.items():
        SQ.write_note(tmp_path / name, klass, cost, agent)
    line = SL._ordered(cfg, tmp_path, sorted(tickets))
    assert line[0].agent == "sh-1", [(w.agent, round(w.waited_s)) for w in line]


def test_the_share_is_a_knob():
    from ddflow.config import Config

    cfg = Config()
    assert cfg.suites.overdue_share == 0.5
    assert SQ.overdue_cap(1800.0, 0.2) == 360.0 and SQ.overdue_cap(0, 0.5) == float("inf")


def test_an_explicit_short_wait_is_aged_by_its_own_budget(tmp_path):
    """roborev 5460: a waiter holding with an explicit `wait_s` of 60 s must be overdue at 30 s
    (share 0.5 of ITS budget), not at 900 s from the configured default -- its note carries
    the budget, so every waiter judges it the same way."""
    from ddflow.config import Config
    from ddflow.services import suitelock as SL

    cfg = Config()
    now_ns = int(SL.CLOCK.wall() * 1e9)
    tickets = {
        f"{now_ns - int(31 * 1e9)}-sh-1.t": ("item", FULL_SUITE, "sh-1", SQ.overdue_cap(60.0, 0.5)),
        f"{now_ns - int(2 * 1e9)}-aa-B.t": ("item", SHORT, "aa-B", 0.0),
    }
    for name, (klass, cost, agent, wait) in tickets.items():
        SQ.write_note(tmp_path / name, klass, cost, agent, wait)
    line = SL._ordered(cfg, tmp_path, sorted(tickets))
    assert line[0].agent == "sh-1", [(w.agent, round(w.waited_s), w.cap_s) for w in line]
    assert line[0].cap_s == 30.0


def test_the_ticket_note_records_the_waiters_cap(tmp_path):
    from ddflow.config import Config
    from ddflow.services import suitelock as SL

    note = SL._note_of(Config(), tmp_path, "sh-1:gate", None, "ci:full", 60.0)
    SQ.write_note(tmp_path / "t", *note)
    assert SQ.read_note(tmp_path / "t")["cap_s"] == 30.0  # 0.5 of this waiter's 60 s
