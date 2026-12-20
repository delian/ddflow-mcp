"""B172dac87a0: a lane exports DDFLOW_OPERATOR_HOME and DDFLOW_HOST_STATE_HOME; the suite must not
read them. tests/test_lane_gate_preflight.py built its operator home from HOME and failed 4 tests
only inside a lane (the bug's title, 'main is red', was wrong: it passed outside one). The suite
now removes both for every test, so a pytest run inside a lane gives the same answers."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

TESTS = Path(__file__).resolve().parent
NODE = (
    "tests/test_lane_gate_preflight.py"
    "::test_a_lane_reaches_the_operators_store_of_a_tool_that_serves_one_of_its_gates"
)


def test_a_preflight_test_passes_with_the_lane_home_variables_exported(tmp_path):
    env = {
        **os.environ,
        "DDFLOW_OPERATOR_HOME": str(tmp_path / "lane-operator"),
        "DDFLOW_HOST_STATE_HOME": str(tmp_path / "lane-host-state"),
    }
    done = subprocess.run(
        [sys.executable, "-m", "pytest", NODE, "-q", "-p", "no:cacheprovider", "-p", "no:xdist"],
        cwd=TESTS.parent,
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    assert done.returncode == 0, done.stdout[-1500:] + done.stderr[-500:]
