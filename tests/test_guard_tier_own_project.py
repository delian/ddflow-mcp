"""B6abd7b8388: a test every selected ci runs does not start ddflow on the real repository.

There it reads the project's whole event log and local settings, so its time and its answer follow
whatever the lanes did last: one help page had a median of 43 s. The helpers that start a command
refuse it, whatever way the path is written."""

from __future__ import annotations

from pathlib import Path

import _cli_helpers as H
import pytest

#: The guard tier's own rule; and what makes this module one the helpers refuse.
ALWAYS = True

ROOT = Path(__file__).resolve().parents[1]
RUNNERS = {
    "run_cli": lambda at: H.run_cli(at, "--version"),
    "run_cli_here": lambda at: H.run_cli_here(at, "help", "verify"),
    "run_cli_each": lambda at: H.run_cli_each(at, [["help", "verify"]]),
    "run_setup": lambda at: H.run_setup(at, ["help", "verify"]),
}


@pytest.mark.parametrize("runner", RUNNERS)
def test_a_guard_cannot_run_a_command_on_the_real_repository(runner):
    with pytest.raises(AssertionError, match="a project of its own"):
        RUNNERS[runner](ROOT / "tests" / "..")


def test_a_guard_runs_it_on_a_project_of_its_own(repo):
    assert H.run_cli_here(repo, "help", "verify")[0] == 0


def test_a_test_that_is_no_guard_may_look_at_the_live_project(monkeypatch):
    """As tests/test_dogfood_state.py does on purpose."""
    monkeypatch.setitem(globals(), "ALWAYS", False)
    assert H._project(ROOT) == ROOT
