"""The suite runs with ddflow's own defaults, not the settings of the shell that started it.

A reviewer order exported for a review reached the tests of a gate run started from the same shell,
and about 30 review tests failed as if the change had broken them (B984c33039d).
"""

from __future__ import annotations

import _isolation as ISO
import pytest

from ddflow.config import Config


def _isolated(tmp_path, **given: str) -> dict[str, str]:
    env = {ISO.HOME_ENV: str(tmp_path), "PATH": "", **given}
    ISO.isolate_environment(env)
    return env


@pytest.mark.parametrize(
    "name",
    [
        "DDFLOW_REVIEW_GATE_ORDER",
        "DDFLOW_REVIEW_MAX_ROUNDS",
        "DDFLOW_CI_WORKERS",
        "DDFLOW_LEASE_TTL_S",
    ],
)
def test_a_setting_of_the_callers_shell_does_not_reach_the_tests(tmp_path, name):
    assert name not in _isolated(tmp_path, **{name: "critic=somebody"})


@pytest.mark.parametrize(
    "name",
    [
        "DDFLOW_TMP_ROOT",  # a setting, but of where this run may write
        "DDFLOW_TEST_FORK_SERVER",
        "DDFLOW_LAUNCH_ROOT",
        "DDFLOW_CI_OWNER_PID",
        "DDFLOW_RUNNING_GATE",
        "DDFLOWISH",
    ],
)
def test_what_is_no_setting_or_says_where_the_run_may_write_stays(tmp_path, name):
    assert _isolated(tmp_path, **{name: "x"})[name] == "x"


def test_the_names_are_the_ones_ddflow_reads(tmp_path, monkeypatch):
    """Named from the packaged defaults, without importing ddflow this early: each name found has
    to be one the configuration takes from the environment."""
    names = ISO.setting_vars()
    assert len(names) > 500 and not any(n.startswith("DDFLOW_TMP_") for n in names)
    monkeypatch.setenv("DDFLOW_REVIEW_MAX_ROUNDS", "7")
    assert "DDFLOW_REVIEW_MAX_ROUNDS" in names and Config.load(tmp_path).review.max_rounds == 7
