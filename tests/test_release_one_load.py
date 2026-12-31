"""Release and heartbeat read and fold the event log once (PP-one-load-merge-complete-release), and
still decide from every event there is when they write."""

from __future__ import annotations

import importlib
import json
import time

import pytest
from _cli_helpers import run_cli_here
from conftest import run_cli
from test_claim_one_load import _holders, proj  # noqa: F401 -- a fixture
from test_write_single_load import ME, Cost

from ddflow.infra.log import EventLog


def _held(repo, item: str = "T1") -> None:
    code, out, err = run_cli_here(repo, "claim", item, "--no-worktree", agent=ME)
    assert code == 0, out + err


@pytest.mark.parametrize("command", [("release", "T1", "--note", "later"), ("heartbeat", "T1")])
def test_it_reads_and_folds_the_log_once(proj, monkeypatch, command):  # noqa: F811
    _held(proj)
    cost = Cost(proj, monkeypatch)
    code, out, err = run_cli_here(proj, *command, agent=ME)
    assert code == 0, out + err
    assert (cost.reads, cost.folds, cost.locked) == (1, 1, 0)


def _meanwhile(monkeypatch, do) -> list:
    """``do()`` once, when the command has loaded the log and has not written yet."""
    HB = importlib.import_module("ddflow.api.lifecycle.heartbeat")
    done = []
    for name, module in (("release", HB.L), ("renew", HB.L)):
        real = getattr(module, name)

        def first(*a, real=real, **k):
            if not done:
                done.append(do())
            return real(*a, **k)

        monkeypatch.setattr(module, name, first)
    return done


@pytest.mark.parametrize("command", ["release", "heartbeat"])
def test_a_lease_that_ended_since_the_load_is_not_released_or_renewed(proj, monkeypatch, command):  # noqa: F811
    _held(proj)
    done = _meanwhile(monkeypatch, lambda: run_cli(proj, "release", "T1", agent=ME)[0])
    code, out, err = run_cli_here(proj, command, "T1", agent=ME)
    assert done == [0] and code == 2, out + err
    assert "T1" not in _holders(proj)


def test_a_lease_another_lane_got_since_the_load_is_not_renewed(proj, monkeypatch):  # noqa: F811
    _held(proj)

    def moved():
        assert run_cli(proj, "release", "T1", agent=ME)[0] == 0
        return run_cli(proj, "claim", "T1", "--no-worktree", agent="lane-b")[0]

    done = _meanwhile(monkeypatch, moved)
    code, out, err = run_cli_here(proj, "heartbeat", "T1", agent=ME)
    assert done == [0] and code == 2, out + err
    assert _holders(proj)["T1"] == "lane-b"


def test_a_lease_kept_alive_beside_the_log_is_renewed_from_its_tree(proj, monkeypatch):  # noqa: F811
    """Its quiet renewals are not in the log. The first renewal, under the caller's own name, fails
    and brings the shared state forward: the lease must not be left as the log has it, long over."""
    monkeypatch.setenv("DDFLOW_LEASE_TTL_S", "600")
    monkeypatch.setenv("DDFLOW_LEASE_GRACE_S", "0")
    later, real = [0.0], time.time
    monkeypatch.setattr(time, "time", lambda: real() + later[0])
    code, out, err = run_cli_here(proj, "--json", "claim", "T1", agent=ME)
    assert code == 0, out + err
    tree = json.loads(out)["worktree"]

    def written() -> int:
        return sum(e.kind == "lease.renewed" for e in EventLog(proj, "r").read_all())

    before = written()
    later[0] = 40  # soon after the claim: kept beside the log
    assert run_cli_here(proj, "heartbeat", "T1", agent=ME)[0] == 0
    assert written() == before, "not a quiet one: this test would prove nothing"
    later[0] = 620  # past the end the log knows, before the one that was kept
    code, out, err = run_cli_here(tree, "heartbeat", "T1", agent="somebody")
    assert code == 0 and "renewed" in out, out + err


def test_a_log_without_events_is_read_once_too(repo, monkeypatch):
    cost = Cost(repo, monkeypatch)
    code, _out, _err = run_cli_here(repo, "heartbeat", "T1", agent=ME)
    assert code != 0 and cost.reads == 1
