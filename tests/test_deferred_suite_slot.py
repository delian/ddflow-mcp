"""The scheduled whole-suite run holds a suite slot like every other whole suite (B-deferred-slot).

It is the largest run there is, and it took none: the host's limit counted the lanes' suites only, so
one more ran beside a full house. The suite here is a script that writes down who holds a slot.
"""

from __future__ import annotations

import json
import subprocess
import sys

import pytest
from conftest import run_cli

from ddflow.api import cirun
from ddflow.config import Config
from ddflow.services import deferred as D
from ddflow.services import suitelock as SL
from ddflow.services.gates import suite_shape as SS
from ddflow.services.gates.defs import GateDef

SUITE = """import json, pathlib, sys
from ddflow.config import Config
from ddflow.services import suitelock as SL
rows, _queued = SL.running(Config.load(pathlib.Path({repo!r})))
pathlib.Path({out!r}).write_text(json.dumps(rows))
print("ok 1 - it ran")
"""


@pytest.fixture
def project(repo, monkeypatch, tmp_path):
    monkeypatch.delenv("DDFLOW_AGENT", raising=False)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("DDFLOW_HOST_STATE_HOME", str(tmp_path / "state"))
    run_cli(repo, "init")
    (repo / ".ddflow" / "config.toml").write_text(
        f'[gate.unit_tests]\ncommand = "{sys.executable} suite.py"\n\n'
        '[test_runner]\nkind = "custom"\nmatch = "suite.py"\nresult_format = "tap"\n\n'
        "[suites]\nmax_concurrent = 1\n[ci]\nsuite_wait_s = 1\n"
    )
    (repo / "suite.py").write_text(SUITE.format(repo=str(repo), out=str(tmp_path / "slots.json")))
    for cmd in (["add", "-A"], ["commit", "-qm", "suite"]):
        subprocess.run(["git", "-C", str(repo), *cmd], check=True)
    sha = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"], check=True, capture_output=True, text=True
    ).stdout.strip()
    D.Store(repo / ".ddflow" / "local" / "deferred.json").add(D.Request("T1", sha, 1.0))
    return repo


def test_the_run_holds_a_slot_and_is_listed(project, tmp_path):
    out = cirun.deferred(project, run=True)
    assert out.data["state"] == "passed", (out.reason, out.data)
    (row,) = json.loads((tmp_path / "slots.json").read_text())
    assert row["holder"].startswith("deferred_full"), row
    assert SL.running(Config.load(project)) == ([], 0)  # given back


def test_with_every_slot_taken_the_run_is_unavailable_never_passed(project, tmp_path):
    with SL.hold(Config.load(project), "a lane's suite"):
        out = cirun.deferred(project, run=True)
    assert out.data["state"] == "unavailable" and out.exit == 2, out.data
    assert not (tmp_path / "slots.json").exists()  # nothing ran beside the full house
    assert out.data["pending"] == ["T1"]


@pytest.mark.parametrize(
    ("gate", "command", "holds"),
    [
        ("deferred_full", "pytest -q tests", True),
        ("deferred_full", "true", False),
        ("member_probe", "pytest -q tests/test_a.py", False),  # a few named tests, no suite
    ],
)
def test_which_runs_of_it_count_as_a_suite(gate, command, holds):
    assert SS._runs_whole_suite(GateDef(id=gate, command=command)) is holds
