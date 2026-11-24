"""SJ-facts: the derived facts a job's condition reads -- churn, files touched, main red, open bugs, an
idle queue, idle minutes, a job's age, a first-run grace -- through ports with fakes.

Git is `FakeGit` (real git in a throwaway repository), the state is a hand-built `State`, main and the
log are injected callables, `now` is a number: no test touches a wall clock. The contract under test is
that an unknowable fact is UNAVAILABLE and never zero or false."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from ddflow.adapters.fakes.git import FakeGit
from ddflow.config import Config
from ddflow.core import firstrun as FR
from ddflow.core.model import Bug, Item, Schedule, State
from ddflow.services import jobfacts as JF

NOW = 1_800_000_000.0
DAY = 86400.0


@pytest.fixture
def git() -> FakeGit:
    return FakeGit()


def ctx_for(
    git, *, st=None, now=NOW + 3600, job=None, events=None, main=None, cfg=None
) -> JF.FactCtx:
    return JF.FactCtx(
        repo=git.repo,
        cfg=cfg or Config(),
        st=st or State(),
        now=now,
        git=git,
        events=events or (lambda: []),
        main=main,
        job=job,
    )


def put(git: FakeGit, name: str, text: str) -> None:
    (git.repo / name).parent.mkdir(parents=True, exist_ok=True)
    git.temp.write(name, text)


def lines(n: int, tag: str = "x") -> str:
    return "".join(f"{tag}{i}\n" for i in range(n))


# -- the contract the condition grammar reads -----------------------------------------------------


def test_the_facts_and_their_types_are_stable():
    assert {n: JF.FACTS[n].type for n in JF.FACTS} == {
        "advisories_new": "int",
        "age_days": "float",
        "churn_lines": "int",
        "files_touched": "int",
        "first_run_wait_s": "float",
        "idle_for_minutes": "float",
        "main_red": "bool",
        "open_bugs": "int",
        "queue_idle": "bool",
    }
    assert [a.name for a in JF.FACTS["churn_lines"].args] == ["since", "globs"]
    assert JF.FACTS["churn_lines"].defaults() == {"since": "last_run", "globs": []}


def test_an_unknown_fact_or_argument_is_unavailable_never_false(git):
    c = ctx_for(git)
    got = JF.evaluate(c, "no_such_fact")
    assert not got.available and got.value is None and "no fact" in got.reason
    bad = JF.evaluate(c, "queue_idle", {"nope": 1})
    assert not bad.available and "no argument" in bad.reason
    assert JF.validate("churn_lines", {"since": "1d"}) == []
    assert JF.validate("churn_lines", {"bogus": 1})


def test_a_fact_that_raises_is_unavailable_with_the_reason(git):
    def boom(ctx, args):
        raise RuntimeError("source exploded")

    JF.FACTS.register(JF.FactDef("zz_boom", JF.INT, "x", boom))
    try:
        got = JF.evaluate(ctx_for(git), "zz_boom")
    finally:
        JF.FACTS.unregister("zz_boom")
    assert not got.available and "RuntimeError: source exploded" in got.reason


# -- churn and files touched ----------------------------------------------------------------------


def _history(git: FakeGit) -> str:
    base = git.head_commit(git.repo)  # the init commit
    git.temp.write("a.py", lines(10))
    put(git, "sub/b.py", lines(4))
    git.temp.write("uv.lock", lines(500, "lock"))
    put(git, "tests/golden/__snapshots__/s.ambr", lines(300, "snap"))
    git.temp.commit("work")
    return base


def test_churn_counts_added_and_deleted_lines_without_lockfiles_and_generated_paths(git):
    base = _history(git)
    got = JF.evaluate(ctx_for(git), "churn_lines", {"since": base})
    assert (
        got.available and got.value == 14
    )  # a.py 10 + sub/b.py 4; the lock and the snapshot are out
    git.temp.write("a.py", lines(3))  # a.py now differs from base by 3 added lines, not 10
    git.temp.commit("shrink")
    assert JF.evaluate(ctx_for(git), "churn_lines", {"since": base}).value == 3 + 4  # base..HEAD


def test_churn_is_limited_to_the_globs(git):
    base = _history(git)
    only = JF.evaluate(ctx_for(git), "churn_lines", {"since": base, "globs": ["sub/**"]})
    assert only.value == 4
    py = JF.evaluate(ctx_for(git), "churn_lines", {"since": base, "globs": ["**/*.py"]})
    assert py.value == 14


def test_the_exclusion_list_is_configurable(git):
    base = _history(git)
    cfg = Config()
    cfg.scheduler.facts_churn_exclude = []
    assert (
        JF.evaluate(ctx_for(git, cfg=cfg), "churn_lines", {"since": base}).value == 14 + 500 + 300
    )


def test_the_same_sha_gives_the_same_value_and_a_question_is_asked_once(git):
    base = _history(git)
    first = ctx_for(git)
    a = JF.evaluate(first, "churn_lines", {"since": base}).value
    used = first.git_calls
    assert JF.evaluate(first, "churn_lines", {"since": base}).value == a
    assert first.git_calls == used  # cached for the evaluation
    assert (
        JF.evaluate(ctx_for(git), "churn_lines", {"since": base}).value == a
    )  # same HEAD, same answer
    JF.evaluate(first, "files_touched", {"since": base})
    assert first.git_calls <= used + 1  # HEAD and the baseline are shared with the first fact


def test_uncommitted_work_does_not_change_the_answer(git):
    base = _history(git)
    before = JF.evaluate(ctx_for(git), "churn_lines", {"since": base}).value
    git.temp.write("a.py", lines(99))  # not committed
    assert JF.evaluate(ctx_for(git), "churn_lines", {"since": base}).value == before


def test_files_touched_counts_files(git):
    base = _history(git)
    assert JF.evaluate(ctx_for(git), "files_touched", {"since": base}).value == 4
    assert (
        JF.evaluate(ctx_for(git), "files_touched", {"since": base, "globs": ["sub/**"]}).value == 1
    )


def test_a_commit_git_does_not_know_is_unavailable_not_zero(git):
    got = JF.evaluate(ctx_for(git), "churn_lines", {"since": "deadbeefdeadbeef"})
    assert not got.available and got.value is None and "not in this repository" in got.reason


def test_a_bad_since_is_unavailable(git):
    got = JF.evaluate(ctx_for(git), "churn_lines", {"since": "yesterday-ish"})
    assert not got.available and "since must be" in got.reason


def test_the_git_call_cap_makes_a_fact_unavailable(git):
    base = _history(git)
    cfg = Config()
    cfg.scheduler.facts_max_git_calls = 1
    got = JF.evaluate(ctx_for(git, cfg=cfg), "churn_lines", {"since": base})
    assert not got.available and "cap" in got.reason


def test_a_number_of_days_back_is_a_baseline(git):
    git.temp.write("a.py", lines(5))
    git.temp.commit("only history")
    # the repo is brand new: nothing is a day old, so the whole history counts
    made = int(git.run(git.repo, "log", "-1", "--format=%ct").out.strip())
    got = JF.evaluate(ctx_for(git, now=made + 3600), "churn_lines", {"since": "1d"})
    assert got.available and got.value >= 5


def test_last_run_uses_the_recorded_sha_else_the_run_time_else_nothing(git):
    base = _history(git)
    job = Schedule(id="audit")
    st = State()
    never = JF.evaluate(ctx_for(git, st=st, job=job), "churn_lines")
    assert not never.available and "never ran" in never.reason
    st.cadences["audit"] = [{"at": "2001-01-01T00:00:00Z", "evidence": {"sha": base}}]
    assert JF.evaluate(ctx_for(git, st=st, job=job), "churn_lines").value == 14
    st.cadences["audit"] = [{"at": "2001-01-01T00:00:00Z", "evidence": {}}]  # no sha: by the time
    by_time = JF.evaluate(ctx_for(git, st=st, job=job), "churn_lines")
    assert by_time.available and by_time.value >= 14  # history is younger than 2001: all of it
    nojob = JF.evaluate(ctx_for(git, st=st), "churn_lines")
    assert not nojob.available and "needs a job" in nojob.reason


# -- state facts ----------------------------------------------------------------------------------


def test_main_red_is_a_bool_and_unknown_is_unavailable(git):
    red = JF.evaluate(ctx_for(git, main=lambda: SimpleNamespace(state="red", red=True)), "main_red")
    green = JF.evaluate(
        ctx_for(git, main=lambda: SimpleNamespace(state="green", red=False)), "main_red"
    )
    assert red.value is True and green.value is False and red.available and green.available
    unknown = JF.evaluate(
        ctx_for(git, main=lambda: SimpleNamespace(state="unknown", red=False, why="no record")),
        "main_red",
    )
    assert not unknown.available and "no record" in unknown.reason
    assert not JF.evaluate(ctx_for(git), "main_red").available  # no source given


def test_open_bugs_counts_open_ones_and_filters_by_the_item_globs(git):
    st = State()
    st.items["T1"] = Item(id="T1", kind="task", globs=["ddflow/api/**"])
    st.items["T2"] = Item(id="T2", kind="task", globs=["docs/**"])
    st.bugs["B1"] = Bug(id="B1", item="T1")
    st.bugs["B2"] = Bug(id="B2", item="T2")
    st.bugs["B3"] = Bug(id="B3", item="T1", fixed_at="2026-01-01T00:00:00Z")
    st.bugs["B4"] = Bug(id="B4", item="T1", invalid_at="2026-01-01T00:00:00Z")
    c = ctx_for(git, st=st)
    assert JF.evaluate(c, "open_bugs").value == 2
    assert JF.evaluate(c, "open_bugs", {"globs": ["ddflow/**"]}).value == 1
    assert JF.evaluate(c, "open_bugs", {"globs": ["nothing/**"]}).value == 0


def test_queue_idle_is_about_live_leases(git):
    st = State()
    c = ctx_for(git, st=st)
    assert JF.evaluate(c, "queue_idle").value is True
    st.active_leases = lambda now, grace=0: {"T1": object()}  # type: ignore[method-assign]
    assert JF.evaluate(ctx_for(git, st=st), "queue_idle").value is False


def _ev(kind: str, ts: str) -> SimpleNamespace:
    return SimpleNamespace(kind=kind, ts=ts)


def test_idle_minutes_run_from_the_newest_agent_event_and_ignore_the_schedule_own(git):
    stamp = "2027-01-15T08:00:00Z"  # epoch 1_800_000_000 is 2027-01-15T08:00:00Z
    events = [
        _ev("lease.acquired", stamp),
        _ev("schedule.fire.claimed", "2027-01-15T08:50:00Z"),
        _ev("cadence.ran", "2027-01-15T08:55:00Z"),
    ]
    c = ctx_for(git, now=NOW + 600, events=lambda: events)
    got = JF.evaluate(c, "idle_for_minutes")
    assert got.available and got.value == pytest.approx(10.0)
    none = JF.evaluate(
        ctx_for(git, events=lambda: [_ev("schedule.fire.claimed", stamp)]), "idle_for_minutes"
    )
    assert not none.available and "no lane, session or lease event" in none.reason


def test_age_days_is_since_the_last_run_else_the_definition(git):
    job = Schedule(id="j", at="2027-01-14T08:00:00Z")
    st = State()
    assert JF.evaluate(ctx_for(git, st=st, job=job, now=NOW), "age_days").value == pytest.approx(
        1.0
    )
    st.cadences["j"] = [{"at": "2027-01-15T04:00:00Z"}]
    assert JF.evaluate(ctx_for(git, st=st, job=job, now=NOW), "age_days").value == pytest.approx(
        4 / 24
    )
    assert not JF.evaluate(ctx_for(git, st=st, now=NOW), "age_days").available
    assert not JF.evaluate(ctx_for(git, job=Schedule(id="k"), now=NOW), "age_days").available


def test_advisories_are_unavailable_until_a_source_exists(git):
    got = JF.evaluate(ctx_for(git), "advisories_new")
    assert not got.available and "SEC-deps" in got.reason


def test_the_first_real_run_is_the_deterministic_instant_inside_the_first_interval(git):
    known = "2027-01-15T08:00:00.000000Z"
    st = State()
    st.first_event_at = known
    job = Schedule(id="bug_hunt", cadence={"every_days": 7})
    at = FR.first_run_at("bug_hunt", known, 7 * DAY)
    got = JF.evaluate(ctx_for(git, st=st, job=job, now=NOW + DAY), "first_run_wait_s")
    assert got.available and got.value == pytest.approx(max(0.0, at - (NOW + DAY)))
    assert JF.evaluate(ctx_for(git, st=st, job=job, now=at + 5), "first_run_wait_s").value == 0.0
    st.cadences["bug_hunt"] = [{"at": "2027-01-16T00:00:00Z"}]  # it has run: nothing to wait for
    assert JF.evaluate(ctx_for(git, st=st, job=job, now=NOW), "first_run_wait_s").value == 0.0
    counted = Schedule(id="c", cadence={"every_tasks": 5})
    assert not JF.evaluate(ctx_for(git, job=counted), "first_run_wait_s").available
    bare = JF.evaluate(ctx_for(git, st=State(), job=job), "first_run_wait_s")
    assert not bare.available and "first event" in bare.reason  # a legacy log: unavailable


# -- the dry run, the ports, the knobs ------------------------------------------------------------


def test_the_dry_run_shows_every_fact_and_why_one_is_unavailable_and_only_reads(git):
    base = _history(git)
    git.calls.clear()
    c = ctx_for(git)
    rows = JF.dry_run_report(
        c,
        [("churn_lines", {"since": base}), ("main_red", {}), ("advisories_new", {}), ("nope", {})],
    )
    by = {r["fact"]: r for r in rows}
    assert by["churn_lines"]["value"] == 14 and by["churn_lines"]["available"] is True
    assert by["main_red"]["available"] is False and by["main_red"]["reason"]
    assert by["advisories_new"]["available"] is False and by["nope"]["available"] is False
    assert by["churn_lines"]["git_calls"] >= 1
    reads = {"rev-parse", "rev-list", "diff", "hash-object"}
    assert {args[1] for verb, args in git.calls if verb == "run"} <= reads


def test_the_facts_read_no_wall_clock_and_no_process_of_their_own():
    root = Path(JF.__file__).parent
    for name in ("jobfacts.py", "jobfacts_git.py", "jobfacts_state.py"):
        src = (root / name).read_text()
        for banned in (
            "time.time",
            "datetime.now",
            "import time",
            "import subprocess",
            "os.environ",
        ):
            assert banned not in src, (name, banned)


def test_the_knobs_default_to_a_small_cap_and_the_lockfiles_out():
    cfg = Config()
    assert cfg.scheduler.facts_max_git_calls == 6
    assert "**/*.lock" in cfg.scheduler.facts_churn_exclude
    assert ".ddflow/**" in cfg.scheduler.facts_churn_exclude
