"""The suite must not read the caller's identity (a lane exports DDFLOW_AGENT)."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
# Tests that failed whenever the shell running pytest exported a lane identity.
VICTIMS = [
    "tests/test_human_gate.py::test_an_unapproved_item_cannot_complete_when_the_gate_is_required",
    "tests/test_human_gate.py::test_workflow_drop_cannot_remove_a_human_gate",
    "tests/test_config_writes.py::test_a_gate_command_that_looks_like_a_number_stays_a_string",
    "tests/test_config_writes.py::test_a_workflow_write_syncs_gitattributes_like_configure",
]
IDENTITY_VARS = (
    "DDFLOW_AGENT",
    "DDFLOW_SESSION_ID",
    "CLAUDE_SESSION_ID",
    "CLAUDE_CODE_SESSION_ID",
    "GEMINI_SESSION_ID",
)


def test_a_pytest_run_under_a_lane_identity_passes_the_identity_reading_tests() -> None:
    env = dict(os.environ)
    env["DDFLOW_AGENT"] = "lane-leak-probe"
    env["CLAUDE_CODE_SESSION_ID"] = "leak-probe-session"
    env.pop("PYTEST_ADDOPTS", None)
    r = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", *VICTIMS],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert r.returncode == 0, r.stdout[-1500:] + r.stderr[-500:]


def test_the_identity_variables_are_cleared_for_every_test() -> None:
    for var in IDENTITY_VARS:
        assert var not in os.environ, var


def test_a_test_may_still_set_the_variable_itself(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DDFLOW_AGENT", "me")
    assert os.environ["DDFLOW_AGENT"] == "me"


def test_the_identity_is_gone_before_collection() -> None:
    probe = ROOT / "tests" / "_identity_collection_probe_tmp.py"
    probe.write_text(
        "import os\nSEEN = os.environ.get('DDFLOW_AGENT')\n\n"
        "def test_seen_at_import():\n    assert SEEN is None, SEEN\n"
    )
    try:
        env = {**os.environ, "DDFLOW_AGENT": "lane-leak-probe"}
        r = subprocess.run(
            [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", str(probe)],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
            timeout=300,
        )
    finally:
        probe.unlink(missing_ok=True)
    assert r.returncode == 0, r.stdout[-1200:]
