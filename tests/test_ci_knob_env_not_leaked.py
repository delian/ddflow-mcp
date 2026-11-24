"""A knob's environment override reaches the ci run, never the project's own test run (Bdee1274a70).

`DDFLOW_CI_TESTS_SCOPE=full ddflow gate run <item> ci` is the only way to a whole-suite ci gate
(the gate has no --full flag), and the variable reached the pytest the run started: every
`test_ci_*` test that asserts the default scope `selected` failed in the gate (41 spurious
failures) and passed without it. A variable a declared knob reads (`DDFLOW_<SECTION>_<KNOB>`) is
ddflow's own setting, consumed by the run that was given it; `[ci].keep_env` names the ones a
project's tests want to see, and a name that is no knob is the project's variable.
"""

from __future__ import annotations

import subprocess

from conftest import run_cli

from ddflow.config import Config
from ddflow.services import ci as CI

SHOW = 'printf "[%s|%s|%s]" "${DDFLOW_CI_TESTS_SCOPE-unset}" "${DDFLOW_MY_OWN-unset}" "${DDFLOW_AGENT-unset}"'


def _adopted(repo):
    run_cli(repo, "init")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "adopt"], check=True)
    return Config.load(repo)


def test_the_ci_command_does_not_see_a_knobs_env_override(repo, monkeypatch):
    cfg = _adopted(repo)
    monkeypatch.setenv("DDFLOW_CI_TESTS_SCOPE", "full")
    monkeypatch.setenv("DDFLOW_MY_OWN", "kept")  # no knob reads it: the project's variable
    tail = CI.run(repo, cfg, base="HEAD", command=SHOW).output_tail
    assert "[unset|kept|" in tail, tail


def test_keep_env_hands_a_knob_override_to_the_project_tests(repo, monkeypatch):
    cfg = _adopted(repo)
    monkeypatch.setenv("DDFLOW_CI_TESTS_SCOPE", "full")
    cfg.ci.keep_env = ["DDFLOW_CI_TESTS_SCOPE"]
    assert "[full|" in CI.run(repo, cfg, base="HEAD", command=SHOW).output_tail
