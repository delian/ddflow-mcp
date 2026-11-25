"""The suite never starts a real systemd scope for a ci suite (B48e41da237).

`[ci].suite_scope` (auto) runs each ci / unit_tests suite in a transient systemd USER scope when
`systemd-run` exists; a test that calls `CI.run` did that on the host. `tests/conftest.py` turns it
off for every test, like `[lanes].job_unit`, and `tests/test_ci_suite_scope.py` turns it back on
with a fake `systemd-run`.
"""

from __future__ import annotations

import os

from ddflow.config import Config

ALWAYS = True  # the suite's own isolation: no import closure reaches it


def test_every_test_runs_with_the_ci_suite_scope_off(tmp_path):
    assert os.environ.get("DDFLOW_CI_SUITE_SCOPE") == "off"
    assert Config.load(tmp_path).ci.suite_scope == "off"
