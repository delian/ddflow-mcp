"""The suite must not read the caller's identity (a lane exports DDFLOW_AGENT)."""

import os
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

from ddflow.services import harnessreg

ROOT = Path(__file__).resolve().parent.parent
# All 6 + 2 tests of the report; test_mcp_tool_profiles::test_the_default_is_the_lean_core
# (the 9th) is baseline-red for another cause (B489f0dccef), so it cannot gate this one.
# Tests that failed whenever the shell running pytest exported a lane identity.
VICTIMS = [
    "tests/test_human_gate.py::test_an_unapproved_item_cannot_complete_when_the_gate_is_required",
    "tests/test_human_gate.py::test_workflow_drop_cannot_remove_a_human_gate",
    "tests/test_human_gate.py::test_the_workflow_description_calls_it_a_human_gate",
    "tests/test_human_gate.py::test_setting_a_pipeline_that_omits_a_human_gate_is_refused",
    "tests/test_human_gate.py::test_the_gate_instruction_tells_the_agent_to_ASK_not_to_record",
    "tests/test_human_gate.py::test_the_completion_blocker_names_approve_not_the_refused_commands",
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
    probe = ROOT / "tests" / f"_identity_collection_probe_{uuid.uuid4().hex}.py"
    # every harness's session variable too, as the shell of any agent would export it
    exported = [var for h in harnessreg.load() if h.env for var in h.env.session_id]
    assert "OPENCODE_SESSION_ID" in exported
    names = ["DDFLOW_AGENT", *exported]
    probe.write_text(
        f"import os\nSEEN = {{n for n in {names!r} if n in os.environ}}\n\n"
        "def test_seen_at_import():\n    assert not SEEN, SEEN\n"
    )
    try:
        env = {**os.environ, **dict.fromkeys(names, "lane-leak-probe")}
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


def test_no_test_inherits_the_caller_an_earlier_test_was() -> None:
    """Bac9a5de32a: a command run inside the test's own process left its `--agent` behind, so the
    next test of the same worker was an agent's and its environment settings were ignored (also
    B7c440ce2a2: tests/test_docs_only_round15.py failed by chance)."""
    probe = ROOT / "tests" / f"_identity_order_probe_{uuid.uuid4().hex}.py"
    probe.write_text(
        "from contextvars import Context, ContextVar\n"
        "from ddflow.config import Config\n"
        "from ddflow.services import identity as ID\n"
        "from ddflow.surfaces.startup import main\n\n"
        "def facts():\n"
        "    return {k: v for k, v in vars(ID).items() if isinstance(v, ContextVar)}\n\n"
        "def test_1_a_command_in_this_process(repo):\n"
        "    main(['--repo', str(repo), '--agent', 'lane-x', 'status'])\n"
        "    assert ID._CLI_ASKED.get() == 'lane-x'\n"
        "    ID._MCP_CALL.set(True)\n\n"
        "def test_2_a_person_again(repo, monkeypatch):\n"
        "    monkeypatch.setenv('DDFLOW_GATES_INERT_CHANGE_TIER', 'on')\n"
        "    assert Config.load(repo).gates.inert_change_tier == 'on'\n"
        "    for name, var in facts().items():\n"
        "        assert var.get() == Context().run(var.get), name\n"
    )
    try:
        r = subprocess.run(
            [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-p", "no:randomly", "-p",
             "no:xdist", str(probe)],
            cwd=ROOT, capture_output=True, text=True, timeout=300,
        )  # fmt: skip
    finally:
        probe.unlink(missing_ok=True)
    assert r.returncode == 0, r.stdout[-1500:]
