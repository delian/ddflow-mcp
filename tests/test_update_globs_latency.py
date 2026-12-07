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
from ddflow.services import identity as ID

AGENT = "agent-holder"
TRACE = False

#: ONE fold, under the lock, for the decision. Nothing else: the config is opened without
#: folding, the lease check and the post-write checks reuse the decision's state, and a glob
#: change moves no wave.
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
    import ddflow.api._base as base
    from ddflow.services.leases import common

    for mod in (base, common):
        real = mod.fold

        def counting(events, _real=real, **kw):
            folds.append(len(events))
            if TRACE:
                import traceback

                print("FOLD", [f.name for f in traceback.extract_stack()[-8:-1]])
            return _real(events, **kw)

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
    assert len(folds) <= FOLDS_PER_GLOB_UPDATE, f"folded {len(folds)} times: {folds}"
    assert not stamps, "a glob change restamped the waves"


def test_a_needs_change_still_restamps(claimed, counts):
    """The skip is for changes no wave depends on only: a dependency edit restamps."""
    _folds, stamps = counts
    run_cli(claimed, "task", "add", "T2", "--title", "T2", "--globs", "z.py")
    out = _update(claimed, add_needs=["T2"])
    assert out.ok, out
    assert stamps, "a needs change must restamp"


def test_a_wait_for_the_events_lock_says_who_holds_it(tmp_path, capsys):
    """Silence is the defect: a writer queued behind another prints one line naming the
    holder once the wait outlasts `[log].lock_wait_notice_s`, and still gets the lock."""
    import threading
    import time

    from ddflow.infra.log import _flock

    lock = tmp_path / "events.lock"
    release = threading.Event()
    held = threading.Event()

    def holder():
        with _flock(lock, 5.0, 0):
            held.set()
            release.wait(5)

    t = threading.Thread(target=holder)
    t.start()
    assert held.wait(5)
    threading.Timer(0.4, release.set).start()
    started = time.monotonic()
    with _flock(lock, 5.0, 0.1):
        pass
    t.join()
    err = capsys.readouterr().err
    assert "waiting for the events lock" in err, err
    assert err.count("waiting for the events lock") == 1
    assert time.monotonic() - started < 5


def test_a_zero_notice_stays_silent(tmp_path, capsys):
    from ddflow.infra.log import _flock

    with _flock(tmp_path / "events.lock", 1.0, 0):
        pass
    assert capsys.readouterr().err == ""
