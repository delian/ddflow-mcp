"""No refusal tells a lane how to switch the command guards off, and no command line can.

A refused `kill` ended "if it is yours lift this with DDFLOW_HOOKS_ALLOW=all". A headless lane did
so, which lifted every guard, and stopped its own ci and critic runs. The switch stays the
operator's, for the environment of a session (docs/guide/security.md); a refusal names a safe verb.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from helpers import git as _git

from ddflow.config import Config
from ddflow.services import forbidden as FB
from ddflow.services.gates import cancel as C
from ddflow.services.gates import running as R

ME = str(os.getpid())  # this test's own process stands in for the live run; nothing is executed


@pytest.fixture
def repo(tmp_path):
    """A primary checkout with an uncommitted event line, a linked tree and a live gate run."""
    _git(tmp_path, "init", "-q")
    events = tmp_path / ".ddflow" / "events"
    events.mkdir(parents=True)
    (events / "a.jsonl").write_text("{}\n")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-qm", "x")
    (events / "a.jsonl").write_text("{}\n{}\n")
    _git(tmp_path, "worktree", "add", "-q", str(tmp_path / "tree"), "-b", "lane")
    (tmp_path / ".venv" / "bin").mkdir(parents=True)
    (tmp_path / ".venv" / "pyvenv.cfg").write_text("home = /usr\n")
    m = R.mark_started(tmp_path, "T1", "ci")
    yield tmp_path
    R.clear_started(m)


#: One command per guard: the list, its @primary entry, a flag, ddflow's own force, the shard
#: discard, the event log's paths, the whole suite, the kill of a gate run, the config files.
GUARDS = {
    "list": "pkill worker",
    "primary": "git reset --hard",
    "flag": "git branch -D x --force",
    "force": "ddflow complete T1 --force",
    "discard": "git checkout -- .",
    "path": "mv .ddflow/events /tmp/x",
    "suite": "pytest -q",
    "kill": f"kill {ME}",
    "config": "rm .ddflow/config.toml",
}


def _check(repo, command, env=None, cwd=None):
    cfg = Config()
    cfg.root = repo
    return FB.check(command, cfg, env=env or {}, cwd=cwd or repo)


def _venv(repo, command="uv pip install -e ."):
    return _check(repo, command, {"VIRTUAL_ENV": str(repo / ".venv")}, repo / "tree")


@pytest.mark.parametrize("guard", GUARDS)
def test_no_refusal_names_the_switch(repo, guard):
    r = _check(repo, GUARDS[guard])
    assert r is not None and "HOOKS_ALLOW" not in r.message(), r


def test_the_shared_venv_refusal_does_not_name_it_either(repo):
    r = _venv(repo)
    assert r is not None and "HOOKS_ALLOW" not in r.message(), r


@pytest.mark.parametrize("guard", GUARDS)
@pytest.mark.parametrize(
    "form",
    [
        "DDFLOW_HOOKS_ALLOW=all {}",
        "env DDFLOW_HOOKS_ALLOW=all {}",
        "export DDFLOW_HOOKS_ALLOW=all; {}",
        "DDFLOW_HOOKS_ALLOW=all sh -c '{}'",
    ],
)
def test_an_assignment_inside_the_command_lifts_nothing(repo, guard, form):
    assert _check(repo, form.format(GUARDS[guard])) is not None


def test_nor_does_it_lift_the_shared_venv_guard(repo):
    assert _venv(repo, "DDFLOW_HOOKS_ALLOW=all uv pip install -e .") is not None


@pytest.mark.parametrize("guard", GUARDS)
def test_the_operators_switch_still_works(repo, guard):
    assert _check(repo, GUARDS[guard], {FB.ENV_ALLOW: "all"}) is None


# -- the kill of a live gate run -------------------------------------------------------------


def test_the_refused_kill_names_the_safe_verb_where_it_works(repo):
    r = _check(repo, f"kill {ME}")  # nobody is known to own it: the verb would refuse
    assert r is not None and "gate cancel" not in r.message(), r
    with C.cancellable(R.live_runs(repo, "T1")[0], C.Owner("lane-a", True)):
        r = _check(repo, f"kill {ME}")
    assert r is not None and "ddflow gate cancel T1 ci" in r.message(), r


@pytest.mark.parametrize(
    "command",
    [
        "X=1 kill {}",
        "env kill {}",
        "env -u HOME X=1 kill -9 {}",
        "sudo kill {}",
        "sudo -n -u root kill -TERM {}",
        "command kill {}",
        "nohup /bin/kill {}",
        "timeout 5 kill -s KILL {}",
        "true && X=1 kill -- -{}",
        "sh -c 'X=1 kill {}'",
    ],
)
def test_a_prefix_does_not_hide_the_kill(repo, command):
    assert _check(repo, command.format(ME)) is not None


@pytest.mark.parametrize("command", ["X=1 kill 999999", "env kill -0 {}", "sudo echo kill {}"])
def test_a_kill_of_something_else_goes_through(repo, command):
    assert _check(repo, command.format(ME)) is None


# -- a marker that is there and cannot be read ----------------------------------------------


@pytest.fixture
def spoilt(repo):
    path = repo / ".ddflow" / "runs" / "T1" / f"ci.running.{ME}.json"
    path.write_text("{ not json")
    return path


def test_an_unreadable_marker_refuses_the_kill_it_names_and_only_that(repo, spoilt):
    r = _check(repo, f"kill {ME}")
    assert r is not None and r.failed, r
    assert _check(repo, "kill 999999") is None and _check(repo, "ls") is None


def test_a_marker_that_vanished_meanwhile_is_no_run(repo, spoilt, monkeypatch):
    real = Path.read_text

    def gone(self, *a, **k):
        if self == spoilt:
            raise FileNotFoundError(self)
        return real(self, *a, **k)

    monkeypatch.setattr(Path, "read_text", gone)
    monkeypatch.setattr(Path, "exists", lambda self: self != spoilt)
    assert _check(repo, f"kill {ME}") is None
