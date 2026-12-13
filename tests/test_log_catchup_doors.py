"""The record doors agents hit most never replay the log while the events lock is held
(Block-replay-doors-hot, the first slice of Block-replay-remaining-doors).

Each door runs on a log that moves during every read made without the lock. Under the lock it
may look at what was appended, never read or fold the whole log again.
"""

from __future__ import annotations

import itertools
from pathlib import Path

import pytest
from conftest import run_cli

import ddflow.api._dedupe as DD
from ddflow.api import decisions as DEC
from ddflow.api import items as I
from ddflow.api import jobs as JOBS
from ddflow.api import plan as PLAN
from ddflow.api import record_update as RU
from ddflow.api.knowledge import bugs as BUGS
from ddflow.api.knowledge import lessons as LESSONS
from ddflow.api.knowledge import memory as MEMORY
from ddflow.api.knowledge import research as RESEARCH
from ddflow.config import Config
from ddflow.core import ids as IDS
from ddflow.core import model as M
from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.infra.log._lock import _HELD, _held_key
from ddflow.services import leases as L
from ddflow.services.actors import Actor
from ddflow.services.ask import engine as ASK


@pytest.fixture(autouse=True)
def _dedupe_on(monkeypatch, _dedupe_off_by_default):
    """The duplicate check, off in the suite, is the dearest read an add makes."""
    monkeypatch.delenv("DDFLOW_DEDUPE_ON_MATCH")


def _seed(repo: Path) -> None:
    run_cli(repo, "init")
    log = EventLog(repo, "seed")
    log.append("phase.added", "P1", {"title": "Phase one"})
    for item in ("T1", "T2"):
        log.append("task.added", item, {"parent": "P1", "title": item, "globs": [f"s/{item}/*"]})
    L.acquire(EventLog(repo, "a"), Config.load(repo), "T1")


class _Replays:
    """Count whole reads and folds of the log, split by whether the events lock was held; a
    writer appends during every one made without it."""

    def __init__(self, repo: Path, monkeypatch) -> None:
        self.held: list[str] = []
        self.free = 0
        self._busy = False
        n = itertools.count()
        key = _held_key(EventLog(repo, "probe").lock_path)
        real_fold, real_read = M.earliest_ts, EventLog.read_all

        def seen(what: str) -> None:
            if self._busy:
                return
            if _HELD.get(key, 0):
                self.held.append(what)
                return
            self.free += 1
            self._busy = True
            try:
                EventLog(repo, "noise").append("session.note", "noise", {"text": f"n{next(n)}"})
            finally:
                self._busy = False

        def folded(events):
            seen("fold")
            return real_fold(events)

        def read(log, *args, **kw):
            seen("read_all")
            return real_read(log, *args, **kw)

        monkeypatch.setattr(M, "earliest_ts", folded)
        monkeypatch.setattr(EventLog, "read_all", read)


@pytest.fixture
def keyed(monkeypatch):
    """Every minted id is re-checked under the lock, as with a key scheme whose key differs
    from the id (the default schemes skip the check)."""
    real = IDS.confirm

    def confirm(cfg, kind, minted, *, used, **fields):
        if callable(used):
            used()
        return real(cfg, kind, minted, used=used, **fields)

    monkeypatch.setattr(IDS, "confirm", confirm)


def _state(repo: Path):
    return fold(EventLog(repo, "reader").read_all(), strict=False)


def _new() -> DD.Answer:
    return DD.Answer("new")


def _bug(repo):
    return BUGS.bug_found(repo, summary="the frobnicator drops widgets", answer=_new(), agent="a")


def _bug_extension(repo):
    first = BUGS.bug_found(repo, summary="alpha beta gamma delta", answer=_new(), agent="a")
    return BUGS.bug_found(
        repo,
        summary="alpha beta gamma delta epsilon",
        severity="high",
        answer=DD.Answer("extends", first.data["id"]),
        agent="a",
    )


def _research(repo):
    finding = RESEARCH.Finding(question="why slow", verdict="THEORETICAL", id="R1", answer=_new())
    return RESEARCH.research_add(repo, finding, agent="a")


def _memory(repo):
    return MEMORY.memory_add(repo, "the build host is shared", answer=_new(), agent="a")


def _lesson(repo):
    draft = LESSONS.LessonDraft(title="hold locks briefly", rule="never fold", answer=_new())
    return LESSONS.lesson_add(repo, draft, agent="a")


def _decision(repo):
    draft = DEC.Draft(title="one view", decision="fold outside the lock", answer=_new())
    return DEC.decision_add(repo, draft, agent="a")


def _job(repo):
    cfg = Config.load(repo)
    log = EventLog(repo, "a")
    jid = JOBS._record(log, cfg, _state(repo), "T1", "true", 1, "x.log", str(repo))
    assert jid


def _task_add(repo):
    return I.task_add(repo, "T9", title="a ninth task", parent="P1", agent="a")


def _phase_add(repo):
    return I.phase_add(repo, "P9", title="a ninth phase", agent="a")


def _update(repo):
    return I.update(repo, "T2", I.ItemEdit(title="renamed"), agent="a")


def _update_claimed_globs(repo):
    return I.update(repo, "T1", I.ItemEdit(add_globs=["s/more/*"]), agent="a")


def _update_bug(repo):
    log = EventLog(repo, "seed")
    log.append("bug.found", "B1", {"summary": "something"})
    return I.update(repo, "B1", I.ItemEdit(title="a title"), agent="a")


def _resolve(repo):
    EventLog(repo, "rival").append("task.added", "T2", {"parent": "P1", "title": "rival T2"})
    contested = _state(repo).items["T2"].contested
    assert contested, "the seed did not contest T2"
    return I.resolve(repo, "T2", keep=contested[0]["event"], refile_as="T2b", agent="a")


def _plan(repo):
    path = repo / "plan.toml"
    path.write_text(
        '[tasks.PL1]\ntitle = "planned"\nacceptance = "the test is green"\nparent = "P1"\n'
    )
    dry = PLAN.plan_apply(repo, str(path), agent="a")
    assert dry.exit == 0, dry.reason
    done = PLAN.plan_apply(
        repo, str(path), apply=True, plan_hash=dry.data["hash"], plan_id="pl", agent="a"
    )
    assert done.exit == 0, done.reason
    return PLAN.plan_confirm(repo, "pl", yes=True, reason="ok", agent="a")


def _person() -> Actor:
    return Actor(
        id="op", role="operator", source="terminal", capabilities=frozenset({ASK.CAP_APPROVE})
    )


def _ask(repo, **kw):
    cfg, log = Config.load(repo), EventLog(repo, "a")
    return cfg, log, ASK.request(log, cfg, subject="s", digest="d", **kw).id


def _ask_answer(repo):
    cfg, log, ask = _ask(repo)
    assert ASK.answer(log, cfg, ask, "approved", actor=_person(), digest="d")["id"] == ask
    ASK.revoke(log, ask, actor=_person())


def _ask_withdraw(repo):
    _cfg, log, ask = _ask(repo)
    ASK.withdraw(log, ask, actor=_person())


def _ask_sweep(repo):
    _cfg, log, ask = _ask(repo)
    assert ASK.sweep(log, now=4e9) == [ask]


def _ask_policy(repo):
    command = ASK.Command(verb="pins.regenerate", tier="t", min_level=1)
    ASK.record_policy(
        EventLog(repo, "a"),
        Config.load(repo),
        subject="s",
        digest="d",
        text="",
        command=command,
        rule_id="r",
        agent="a",
    )


DOORS = [
    _bug,
    _bug_extension,
    _research,
    _memory,
    _lesson,
    _decision,
    _job,
    _task_add,
    _phase_add,
    _update,
    _update_claimed_globs,
    _update_bug,
    _resolve,
    _plan,
    _ask_answer,
    _ask_withdraw,
    _ask_sweep,
    _ask_policy,
]


@pytest.mark.parametrize("door", DOORS, ids=lambda d: d.__name__.lstrip("_"))
def test_the_door_never_replays_the_log_under_the_lock(repo, monkeypatch, keyed, door):
    _seed(repo)
    replays = _Replays(repo, monkeypatch)

    out = door(repo)

    assert out is None or out.exit == 0, out.reason
    assert replays.free >= 1, "nothing was read: the counter is not wired"
    assert replays.held == [], f"under the events lock: {replays.held}"


def _after_the_first_check(monkeypatch, then) -> list[int]:
    """Run ``then`` once a duplicate check has answered; the list counts the checks."""
    real, calls = DD.check_add, []

    def checked_then_raced(*args, **kw):
        out = real(*args, **kw)
        calls.append(1)
        then(len(calls))
        return out

    monkeypatch.setattr(DD, "check_add", checked_then_raced)
    return calls


def test_a_task_filed_between_the_check_and_the_lock_is_screened(repo, monkeypatch):
    """The duplicate check runs outside the lock; a record landing before the lock is taken
    must still be seen by it."""
    _seed(repo)
    title = "migrate the quokka ledger to parquet"

    def rival(n):
        if n == 1:
            data = {"parent": "P1", "title": title}
            EventLog(repo, "rival").append("task.added", "R9", data)

    _after_the_first_check(monkeypatch, rival)

    I.task_add(repo, "T9", title=title, parent="P1", agent="a")

    assert "T9" not in _state(repo).items, "a copy of a task filed meanwhile was added"


def test_a_task_reworded_between_the_check_and_the_lock_is_screened(repo, monkeypatch):
    """An edit can turn a record the check never named into the duplicate."""
    _seed(repo)
    title = "migrate the quokka ledger to parquet"

    def rival(n):
        if n == 1:
            EventLog(repo, "rival").append("task.updated", "T2", {"title": title})

    calls = _after_the_first_check(monkeypatch, rival)

    out = I.task_add(repo, "T9", title=title, parent="P1", agent="a")

    assert len(calls) == 2, "the check was not repeated"
    assert "T9" not in _state(repo).items, f"a copy of a reworded task was added: {out.data}"


def test_a_priority_change_meanwhile_does_not_repeat_the_check(repo, monkeypatch):
    _seed(repo)

    def rival(n):
        if n == 1:
            EventLog(repo, "rival").append("task.updated", "T2", {"priority": 5})

    calls = _after_the_first_check(monkeypatch, rival)

    out = I.task_add(repo, "T9", title="a ninth task", parent="P1", agent="a")

    assert out.exit == 0, out.reason
    assert len(calls) == 1


def test_a_claim_on_the_record_to_extend_is_seen(repo, monkeypatch):
    """Text goes onto a task only while nobody holds it: a claim landing after the check
    must turn the extension into a task of its own."""
    _seed(repo)
    cfg = Config.load(repo)

    def rival(n):
        if n == 1:
            L.acquire(EventLog(repo, "rival"), cfg, "T2")

    _after_the_first_check(monkeypatch, rival)

    out = I.task_add(
        repo,
        "T9",
        title="more for the second task",
        parent="P1",
        answer=DD.Answer("duplicate_of", "T2"),
        agent="a",
    )

    assert out.exit == 0, out.reason
    assert "T9" in _state(repo).items, "text was appended to a task another agent had claimed"


def test_an_add_on_a_queue_that_never_rests_still_ends(repo, monkeypatch):
    """A new record lands after every check: the screen is repeated `[lease].fold_retries`
    times and the last one is made under the lock."""
    _seed(repo)
    calls = _after_the_first_check(
        monkeypatch,
        lambda n: EventLog(repo, "rival").append("memory.recorded", f"m{n}", {"text": f"f{n}"}),
    )

    out = I.task_add(repo, "T9", title="a ninth task", parent="P1", agent="a")

    assert out.exit == 0, out.reason
    assert len(calls) == Config.load(repo).lease.fold_retries + 2


def test_a_task_taking_a_bug_id_meanwhile_is_the_one_updated(repo, monkeypatch):
    """The item-or-record choice made without the lock is made again under it."""
    _seed(repo)
    EventLog(repo, "seed").append("bug.found", "B1", {"summary": "something"})
    real = RU._fold_set_lists

    def raced(edit, extra):
        EventLog(repo, "rival").append("task.added", "B1", {"parent": "P1", "title": "rival"})
        return real(edit, extra)

    monkeypatch.setattr(RU, "_fold_set_lists", raced)

    out = I.update(repo, "B1", I.ItemEdit(title="mine"), agent="a")

    assert out.exit == 0, out.reason
    assert _state(repo).items["B1"].title == "mine"


def test_an_update_still_reports_what_it_dropped(repo):
    """The item an update started from is not rewritten by the reads that follow its append."""
    _seed(repo)
    run_cli(repo, "update", "T1", "--tags", "keep,lose")

    out = I.update(repo, "T1", I.ItemEdit(tags=["keep"], globs=["s/new/*"]), agent="a")

    assert out.exit == 0, out.reason
    assert out.data["tags_dropped"] == ["lose"]
    assert out.data["globs_dropped"] == ["s/T1/*"]
