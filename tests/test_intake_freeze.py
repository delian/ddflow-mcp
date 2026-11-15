"""The phase-add intake freeze (D-scope-focus-2026-11).

`[intake]` keeps ddflow from growing without bound: while `intake.freeze_at` or more
tasks are open, `phase add` ships in WARN mode (say the intake is over the threshold
but still add, so adoption never breaks on day one) and enforces only once the
operator sets `intake.freeze = 'enforce'`, which refuses the phase and names the next
step (r-safe-by-default). `task add` and `bug found` are never checked: bugs and the
Now list are excepted, and only a NEW PHASE is frozen.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli

from ddflow import api
from ddflow.core.model import fold
from ddflow.infra.log import EventLog

REFUSED = 3


def _events(repo):
    return EventLog(repo, "reader").read_all()


def _open_tasks(repo):
    st = fold(_events(repo), strict=False)
    return [t.id for t in st.tasks() if not t.terminal]


def _freeze(repo, mode, at):
    assert run_cli(repo, "config", "--set", "intake.freeze", mode)[0] == 0
    assert run_cli(repo, "config", "--set", "intake.freeze_at", at)[0] == 0


def test_default_is_warn_and_still_adds_the_phase(repo):
    assert run_cli(repo, "init")[0] == 0
    run_cli(repo, "config", "--set", "intake.freeze_at", "1")
    assert run_cli(repo, "task", "add", "T1", "--title", "open work")[0] == 0
    code, _out, err = run_cli(repo, "phase", "add", "P1", "--title", "still allowed")
    assert code == 0, err
    assert "intake freeze" in err, err
    assert fold(_events(repo), strict=False).items["P1"].kind == "phase"


def test_enforce_refuses_a_phase_at_or_above_the_threshold(repo):
    assert run_cli(repo, "init")[0] == 0
    _freeze(repo, "enforce", "1")
    assert run_cli(repo, "task", "add", "T1", "--title", "open work")[0] == 0
    before = len(_events(repo))
    code, out, err = run_cli(repo, "phase", "add", "P1", "--title", "frozen out")
    assert code == REFUSED, out + err
    assert "1 tasks are open" in err, err
    assert "finish open work" in err, err
    assert "intake.freeze_at" in err, err
    assert len(_events(repo)) == before, "a refusal records nothing"
    assert "P1" not in fold(_events(repo), strict=False).items


def test_enforce_allows_a_phase_below_the_threshold(repo):
    assert run_cli(repo, "init")[0] == 0
    assert run_cli(repo, "config", "--set", "intake.freeze", "enforce")[0] == 0
    assert run_cli(repo, "config", "--set", "intake.freeze_at", "5")[0] == 0
    assert run_cli(repo, "task", "add", "T1", "--title", "one open task")[0] == 0
    code, _out, err = run_cli(repo, "phase", "add", "P1", "--title", "under the cap")
    assert code == 0, err
    assert "P1" in fold(_events(repo), strict=False).items


def test_off_disables_the_check(repo):
    assert run_cli(repo, "init")[0] == 0
    _freeze(repo, "off", "1")
    assert run_cli(repo, "task", "add", "T1", "--title", "open work")[0] == 0
    code, _out, err = run_cli(repo, "phase", "add", "P1", "--title", "no freeze")
    assert code == 0, err
    assert "intake freeze" not in err


def test_task_add_is_never_frozen(repo):
    """Bugs and the Now list are excepted: `task add` is not a new phase."""
    assert run_cli(repo, "init")[0] == 0
    _freeze(repo, "enforce", "1")
    assert run_cli(repo, "task", "add", "T1", "--title", "first open task")[0] == 0
    # One open task is at the threshold, but a task is filed anyway.
    code, _out, err = run_cli(repo, "task", "add", "T2", "--title", "second open task")
    assert code == 0, err


def test_freeze_at_zero_is_refused_as_invalid(repo):
    assert run_cli(repo, "init")[0] == 0
    code, _out, err = run_cli(repo, "config", "--set", "intake.freeze_at", "0")
    assert code != 0, err
    assert "intake.freeze" in err or "off" in err
