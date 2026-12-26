"""`ddflow gate cancel` stops a lane's own gate run, and only that (B2ac3666f64).

The command hook refuses `kill` on a live gate run, and its refusal named the switch that lifts
every guard. The safe way out: the run's owner asks ddflow to end it. The owning process alone is
signalled, after its identity is read again; it ends its own children and records the outcome.
"""

from __future__ import annotations

import json
import os
import signal
from pathlib import Path

import pytest
from conftest import run_cli
from test_gate_run_killed import _gate, _setup, _start
from whole_suite_asked import whole_suite_asked  # noqa: F401 -- autouse, by import

from ddflow.adapters.fakes.proccontrol import FakeProcControl
from ddflow.adapters.proccontrol import ProcState
from ddflow.adapters.procscan import ProcInfo
from ddflow.services.gates import cancel as C
from ddflow.services.gates import running as R

OK, NOTHING, REFUSED = 0, 2, 3
RUN, CHILD, GRANDCHILD, OTHER = 100, 101, 102, 200
pytestmark = pytest.mark.skipif(os.name != "posix", reason="signals are POSIX")


def _state(pid, ppid, start="s", argv=("x",)):
    return ProcState(pid, start, argv, pid, ppid)


class Table:
    """The process table a `FakeProcControl` holds, as `ProcTable` reads it."""

    def __init__(self, ctl, unreadable=()):
        self.ctl, self.unreadable = ctl, unreadable

    def snapshot(self):
        rows = [ProcInfo(p.pid, p.ppid, "x", p.argv, 1) for p in self.ctl.table.values()]
        return rows + [ProcInfo(pid, RUN, "x", ("x",), 1) for pid in self.unreadable]


class Clock:
    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now

    def sleep(self, s):
        self.now += s


def _marker(tmp_path, pid=RUN, start="s", gate="ci"):
    d = tmp_path / ".ddflow" / "runs" / "T1"
    d.mkdir(parents=True, exist_ok=True)
    path = d / f"{gate}.running.{pid}.json"
    m = R.Marker("T1", gate, pid, start, "h", "2026-01-01T00:00:00Z", str(path))
    path.write_text(json.dumps(m.__dict__))
    return m


def _stop(m, ctl, **kw):
    table = kw.pop("table", None) or Table(ctl)
    return C.stop(m, ctl, table, Clock(), grace_s=5, **kw)


# -- who may -------------------------------------------------------------------------------

ME = C.Owner("lane-a", True, "")


@pytest.mark.parametrize(
    ("owner", "caller", "says"),
    [
        (ME, C.Owner("lane-a", True, ""), ""),
        (ME, C.Owner("lane-a", True, "other-session"), ""),  # a typed name is the lane
        (ME, C.Owner("lane-b", True, ""), "lane-a"),
        (None, C.Owner("lane-a", True, ""), "not known"),
        # a name derived from the tree is shared by everyone in it: the session must match too
        (C.Owner("host-tree", False, "s1"), C.Owner("host-tree", False, "s1"), ""),
        (C.Owner("host-tree", False, "s1"), C.Owner("host-tree", False, "s2"), "session"),
        (C.Owner("host-tree", False, ""), C.Owner("host-tree", False, ""), "session"),
        (C.Owner("host-tree", False, "s1"), C.Owner("host-tree", True, "s1"), ""),
        (C.Owner("host-tree", False, "s1"), C.Owner("host-tree", True, ""), "session"),
    ],
)
def test_only_the_owner_may_cancel(owner, caller, says):
    why = C.not_the_owner(owner, caller)
    assert (says in why) if says else why == "", why


def test_the_operator_may_cancel_a_known_lanes_run():
    assert C.not_the_owner(ME, C.Owner("", False, ""), person=True) == ""
    assert "not known" in C.not_the_owner(None, C.Owner("", False, ""), person=True)


# -- what is signalled ---------------------------------------------------------------------


def test_the_owning_process_alone_is_signalled_and_a_leftover_child_after_it(tmp_path):
    ctl = FakeProcControl(
        [_state(RUN, 1), _state(CHILD, RUN), _state(GRANDCHILD, CHILD), _state(OTHER, 1)]
    )
    done = _stop(_marker(tmp_path), ctl)
    assert ctl.signals[0] == (RUN, signal.SIGTERM, False)
    assert sorted(ctl.signals[1:]) == [
        (CHILD, signal.SIGKILL, False),
        (GRANDCHILD, signal.SIGKILL, False),
    ]
    assert done.ended and sorted(done.killed) == [CHILD, GRANDCHILD] and OTHER in ctl.table


def test_a_pid_that_is_another_process_by_now_is_never_signalled(tmp_path):
    ctl = FakeProcControl([_state(RUN, 1, start="later")])
    done = _stop(_marker(tmp_path), ctl)
    assert ctl.signals == [] and not done.signalled


@pytest.mark.parametrize("start", ["", "s"])
def test_a_run_whose_identity_cannot_be_read_is_not_signalled(tmp_path, start):
    ctl = FakeProcControl([] if start else [_state(RUN, 1)])
    done = _stop(_marker(tmp_path, start=start), ctl)
    assert ctl.signals == [] and not done.signalled


def test_a_child_that_cannot_be_read_again_is_listed_not_killed(tmp_path):
    ctl = FakeProcControl([_state(RUN, 1)])
    done = _stop(_marker(tmp_path), ctl, table=Table(ctl, unreadable=(CHILD,)))
    assert done.left == [CHILD] and [s[0] for s in ctl.signals] == [RUN]


def test_a_child_that_cannot_be_signalled_is_listed(tmp_path):
    class NotOurs(FakeProcControl):
        def signal(self, pid, sig, *, group=False):
            return super().signal(pid, sig, group=group) if pid == RUN else False

    ctl = NotOurs([_state(RUN, 1), _state(CHILD, RUN)])
    done = _stop(_marker(tmp_path), ctl)
    assert done.killed == [] and done.left == [CHILD]


def test_a_child_that_ends_while_it_is_looked_at_is_not_listed(tmp_path):
    class Ending(FakeProcControl):
        def inspect(self, pid):
            found = super().inspect(pid)
            if pid == CHILD and self.signals:
                self.table.pop(CHILD, None)
                return None
            return found

    done = _stop(_marker(tmp_path), Ending([_state(RUN, 1), _state(CHILD, RUN)]))
    assert done.killed == [] and done.left == []


def test_a_child_whose_pid_was_reused_is_left_alone(tmp_path):
    class Reuse(FakeProcControl):
        def signal(self, pid, sig, *, group=False):
            sent = super().signal(pid, sig, group=group)
            self.table[CHILD] = _state(CHILD, 1, start="later")
            return sent

    ctl = Reuse([_state(RUN, 1), _state(CHILD, RUN)])
    done = _stop(_marker(tmp_path), ctl)
    assert done.killed == [] and CHILD in ctl.table


def test_a_run_that_does_not_end_is_said_and_its_children_stay(tmp_path):
    ctl = FakeProcControl([_state(RUN, 1), _state(CHILD, RUN)], stubborn={RUN})
    done = _stop(_marker(tmp_path), ctl)
    assert done.signalled and not done.ended and [s[0] for s in ctl.signals] == [RUN]


def test_a_server_that_goes_on_after_its_run_ended_keeps_its_children(tmp_path):
    """The run ends when its marker goes; the process may live on and serve others."""

    class Server(FakeProcControl):
        def signal(self, pid, sig, *, group=False):
            self.signals.append((pid, sig, group))
            Path(m.path).unlink()
            return True

    m = _marker(tmp_path)
    ctl = Server([_state(RUN, 1), _state(CHILD, RUN)])
    done = _stop(m, ctl)
    assert done.ended and done.killed == [] and [s[0] for s in ctl.signals] == [RUN]


def test_a_run_that_clears_its_marker_before_it_exits_leaves_no_child(tmp_path):
    """The ordinary order: the outcome is recorded, the marker goes, then the process does."""

    class Slow(FakeProcControl):
        left = 5  # looks at the run until it is gone

        def signal(self, pid, sig, *, group=False):
            if pid != RUN:
                return super().signal(pid, sig, group=group)
            self.signals.append((pid, sig, group))
            Path(m.path).unlink()
            return True

        def inspect(self, pid):
            if pid == RUN and self.signals:
                self.left -= 1
                if self.left <= 0:
                    self.table.pop(RUN, None)
            return super().inspect(pid)

    m = _marker(tmp_path)
    ctl = Slow([_state(RUN, 1), _state(CHILD, RUN)])
    done = _stop(m, ctl)
    assert done.gone and done.killed == [CHILD]


def test_another_registered_run_and_the_scheduled_suite_below_it_are_spared(tmp_path):
    suite = ("ddflow", "ci", "deferred", "run")
    ctl = FakeProcControl(
        [
            _state(RUN, 1),
            _state(CHILD, RUN),
            _state(GRANDCHILD, CHILD),
            _state(103, RUN, argv=suite),
        ]
    )
    done = _stop(_marker(tmp_path), ctl, spare=lambda pid: pid == CHILD)
    assert done.killed == [] and {CHILD, GRANDCHILD, 103} <= set(ctl.table)


# -- the owner file ------------------------------------------------------------------------


def test_the_owner_stands_beside_the_marker_which_older_versions_still_read(tmp_path):
    """An older ddflow refuses a marker with a field it does not know and then sees no run."""
    m = R.mark_started(tmp_path, "T1", "ci")
    try:
        with C.cancellable(m, ME):
            assert C.run_owner(m) == ME
            assert set(json.loads(Path(m.path).read_text())) == set(R.Marker.__dataclass_fields__)
            assert [x.pid for x in R.live_runs(tmp_path, "T1")] == [os.getpid()]
        assert C.run_owner(m) is None  # no handler any more: a signal would end it unrecorded
    finally:
        R.clear_started(m)


def test_an_owner_file_of_a_reused_pid_names_nobody(tmp_path):
    m = _marker(tmp_path)
    with C.cancellable(m, ME):
        assert C.run_owner(m) == ME
        assert C.run_owner(R.Marker(**{**m.__dict__, "pid_start": "later"})) is None


# -- end to end: a run this test started ---------------------------------------------------


def _cancel(repo, *words, agent="lane-a"):
    return run_cli(repo, "gate", "cancel", *words, agent=agent)


@pytest.fixture
def running(repo, tmp_path, monkeypatch):
    for name in ("DDFLOW_AGENT", "CLAUDECODE"):
        monkeypatch.delenv(name, raising=False)
    tree, began = _setup(repo, tmp_path)  # a person sets the gate's command
    assert run_cli(tree, "release", "T1")[0] == OK
    monkeypatch.setenv("DDFLOW_AGENT", "lane-a")
    assert run_cli(repo, "claim", "T1")[0] == OK  # with a worktree, where the gate runs
    p = _start(repo, began)
    monkeypatch.delenv("DDFLOW_AGENT")
    yield repo, p
    if p.poll() is None:
        os.killpg(p.pid, signal.SIGKILL)
    p.communicate(timeout=30)


def test_a_lane_cancels_its_own_run_and_it_is_recorded_unavailable(running):
    repo, p = running
    code, out, err = _cancel(repo, "T1", "unit_tests", agent="lane-b")
    assert code == REFUSED and "lane-a" in out + err and p.poll() is None, out + err
    code, out, err = _cancel(repo, "T1", "unit_tests")
    assert code == OK, out + err
    p.communicate(timeout=60)
    gate = _gate(repo)
    assert gate["outcome"] == "unavailable" and "cancelled by lane-a" in gate["reason"], gate
    assert not list((repo / ".ddflow" / "runs").rglob("*.json"))


def test_another_lanes_run_of_the_same_gate_does_not_hold_ones_own_back(tmp_path, monkeypatch):
    from ddflow.api.gates import _cancel as A

    mine, theirs = _marker(tmp_path, pid=RUN), _marker(tmp_path, pid=OTHER)
    owners = {RUN: ME, OTHER: C.Owner("lane-b", True)}
    monkeypatch.setattr(A.RUN, "live_runs", lambda _r, _i: [theirs, mine])
    monkeypatch.setattr(A.C, "run_owner", lambda m: owners[m.pid])
    stopped = []
    monkeypatch.setattr(
        A, "_stop", lambda _r, m, _by: stopped.append(m.pid) or (m, C.Stopped(True, True, True))
    )
    assert run_cli(tmp_path, "init")[0] == OK
    out = A.cancel(tmp_path, "T1", "ci", agent="lane-a")
    assert stopped == [RUN] and out.exit == OK and out.data["pids"] == [RUN], out
    assert out.data["others"] == [OTHER]


def test_the_answer_says_what_was_left_and_claims_nothing_about_whose_it_is():
    from types import SimpleNamespace

    from ddflow.surfaces.declared.lifecycle_cli import cancel_text

    data = {"outcome": "unavailable", "killed": [1], "left": [2], "others": [3]}
    said = cancel_text(SimpleNamespace(data=data), {"id": "T1", "gate": "ci"})
    assert "killed: [1]" in said and "not ended by the signal: [2]" in said
    assert "not cancelled: [3]" in said and "yours" not in said and "ours" not in said


def test_with_no_run_there_is_nothing_to_cancel(repo, tmp_path):
    _setup(repo, tmp_path)
    code, out, err = _cancel(repo, "T1", "unit_tests")
    assert code == NOTHING and "no run" in out + err, out + err


def test_a_call_from_inside_the_run_is_refused(repo, tmp_path, monkeypatch):
    _setup(repo, tmp_path)
    m = R.mark_started(repo, "T1", "ci")  # this process stands in for the run
    try:
        with C.cancellable(m, ME):
            code, out, err = _cancel(repo, "T1", "ci")
        assert code == REFUSED and "inside" in out + err, out + err
    finally:
        R.clear_started(m)
