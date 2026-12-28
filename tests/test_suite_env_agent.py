"""B9cca7478fe: the suite's environment is one an agent's command accepts.

An agent may not loosen a person-only setting by a variable: ddflow drops the value and says so on
stderr, so every test that compares an agent's output failed. The suite may neither set such a
value nor pass on one the runner's own shell carries. A module of its own: no fixture of its own
may stand between `conftest` and these.
"""

from __future__ import annotations

import os

from conftest import run_cli


def test_the_suite_carries_no_standards_override_of_its_own_or_of_the_runner():
    assert "DDFLOW_GATES_STANDARDS_NEEDS_REVIEWER" not in os.environ


def test_an_agents_command_in_the_suite_drops_no_environment_value(repo):
    run_cli(repo, "init")
    code, out, err = run_cli(repo, "config", "--explain", agent="a1")
    assert code == 0, out + err
    assert "is ignored: " not in err, err
