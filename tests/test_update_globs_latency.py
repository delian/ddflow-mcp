"""`update --add-globs` is cheap (bug B-update-add-globs-slow): it took over two minutes on a
loaded host because one command folded the whole log many times and then restamped every
wave over a change no wave depends on. Wall clock is useless on a shared host, so the budget
is counted in the expensive operations, as `tests/test_cli_latency.py` does: folds of the
whole log, and restamps (a restamp folds again and plans every item)."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli

from ddflow.api import lifecycle as A
from ddflow.api import waves as waves_mod
from ddflow.api import waves_auto
from ddflow.api.items import ItemEdit, update
from ddflow.config import Config
from ddflow.infra.log import EventLog
from ddflow.services import identity as ID

AGENT = "agent-holder"
TRACE = False

#: ONE fold of the whole log for the decision (taken before the lock; under it only what was
#: appended since is applied). Nothing else: the config is opened without folding, the lease
#: check and the post-write checks reuse the decision's state, and a glob change moves no wave.
FOLDS_PER_GLOB_UPDATE = 1


@pytest.fixture
def claimed(repo):
    run_cli(repo, "init")
    assert run_cli(repo, "task", "add", "T1", "--title", "T1", "--globs", "a.py")[0] == 0
    assert A.claim(repo, "T1", no_worktree=True, agent=AGENT).ok
    return repo


@pytest.fixture
def counts(monkeypatch):
    folds: list[int] = []
    stamps: list[int] = []
    from ddflow.core import model

    real_fold = model.fold

    def counting(events, *a, **kw):
        folds.append(len(events))
        if TRACE:
            import traceback

            print("FOLD", [f.name for f in traceback.extract_stack()[-8:-1]])
        return real_fold(events, *a, **kw)

    # EVERY ddflow module that binds `fold`, found rather than listed: a list went stale when
    # the lease fold moved to `services.logview` (B3b2247cebb).
    for name, mod in list(sys.modules.items()):
        if name.split(".")[0] == "ddflow" and getattr(mod, "fold", None) is real_fold:
            monkeypatch.setattr(mod, "fold", counting)
    # The suite may run from a linked worktree, where the guard under test is switched off.
    monkeypatch.setattr(
        waves_auto.PATHS, "running_from_linked_worktree_against", lambda _repo: False
    )
    real_restamp = waves_mod.restamp

    def restamp(*a, **kw):
        stamps.append(1)
        return real_restamp(*a, **kw)

    monkeypatch.setattr(waves_mod, "restamp", restamp)
    return folds, stamps


def _update(repo, **edit):
    cfg = Config.load(repo)
    cfg.waves.auto_stamp = True  # the fixture project switches it off; this is the default
    log, _who = ID.open_log(repo, cfg, AGENT, bind_cfg=True)
    with waves_auto.keep_stamped(repo, cfg, log, AGENT):
        return update(repo, "T1", ItemEdit(**edit), agent=AGENT)


def test_a_glob_only_update_folds_at_most_once_and_restamps_nothing(claimed, counts):
    folds, stamps = counts
    out = _update(claimed, add_globs=["b.py"])
    assert out.ok, out
    # == not <=: a patch the production path never reaches would leave `folds` empty and
    # pass on the unfixed tree too.
    assert len(folds) == FOLDS_PER_GLOB_UPDATE, f"folded {len(folds)} times: {folds}"
    assert not stamps, "a glob change restamped the waves"


def test_a_needs_change_still_restamps(claimed, counts):
    """The skip is for changes no wave depends on only: a dependency edit restamps."""
    _folds, stamps = counts
    run_cli(claimed, "task", "add", "T2", "--title", "T2", "--globs", "z.py")
    out = _update(claimed, add_needs=["T2"])
    assert out.ok, out
    assert stamps, "a needs change must restamp"


def _contended(monkeypatch, lock, notice_s):
    """Take ``lock`` on another thread, then wait for it with ``notice_s``. The holder lets go
    at the waiter's FIRST poll sleep, so the wait is real and no clock decides the outcome.
    Returns how many times the waiter slept."""
    import threading
    import time

    from ddflow.adapters import fsio as fsio_mod
    from ddflow.infra.log import _flock

    release, held, sleeps = threading.Event(), threading.Event(), []

    def holder():
        with _flock(lock, 5.0, 0):
            held.set()
            release.wait(10)

    t = threading.Thread(target=holder)
    t.start()
    assert held.wait(10)
    real_sleep = time.sleep

    def sleeping(secs):
        if threading.current_thread() is t:  # `time.sleep` is process-wide: only the waiter counts
            return real_sleep(secs)
        sleeps.append(secs)
        release.set()
        t.join(10)
        real_sleep(0)

    monkeypatch.setattr(fsio_mod.time, "sleep", sleeping)
    with _flock(lock, 5.0, notice_s):
        pass
    return sleeps


def test_a_wait_for_the_events_lock_says_who_holds_it(tmp_path, monkeypatch, capsys):
    """Silence is the defect: a writer queued behind another prints a line naming the holder
    once the wait outlasts `[log].lock_wait_notice_s`, and still gets the lock."""
    from ddflow.infra.log import _lock

    asked = []
    monkeypatch.setattr(_lock, "_holder_note", lambda path: asked.append(path) or " Held by test.")
    sleeps = _contended(monkeypatch, tmp_path / "events.lock", 1e-9)
    err = capsys.readouterr().err
    assert sleeps, "the lock was never contended: the test proves nothing"
    assert "waiting for the events lock" in err and "Held by test." in err, err
    assert len(asked) == 1  # said once, not on every poll


def test_a_zero_notice_stays_silent_even_when_the_wait_is_real(tmp_path, monkeypatch, capsys):
    sleeps = _contended(monkeypatch, tmp_path / "events.lock", 0)
    assert sleeps, "the lock was never contended: the test proves nothing"
    assert capsys.readouterr().err == ""


def test_a_pinned_fold_answers_only_for_its_own_log(repo, tmp_path):
    """`pinned_fold` hands back the caller's fold inside the block, for the log it was taken
    from; a fold of another project's log inside the block reads that log."""
    from ddflow.services.leases import common

    run_cli(repo, "init")
    other = tmp_path / "other"
    other.mkdir()
    run_cli(other, "init")
    mine, theirs = EventLog(repo, AGENT), EventLog(other, AGENT)
    sentinel = common._fold(mine)
    with common.pinned_fold(mine, sentinel):
        assert common._fold(mine) is sentinel
        assert common._fold(theirs) is not sentinel
    assert common._fold(mine) is not sentinel  # the pin ends with the block


def test_update_still_rehomes_pre_upgrade_leases(claimed, monkeypatch):
    """`_load` re-homed a clone's pre-B190 leases before any command planned from the log;
    `update` no longer calls `_load`, so it must do it itself (roborev, B205)."""
    seen = []

    def rehome(log, cfg, st, layer):
        seen.append(layer)
        return []

    monkeypatch.setattr(ID, "rehome_pre_upgrade_leases", rehome)
    assert update(claimed, "T1", ItemEdit(add_globs=["b.py"]), agent=AGENT).ok
    assert len(seen) == 1
