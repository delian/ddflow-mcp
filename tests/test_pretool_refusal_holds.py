"""A refusal a pre-tool guard has reached survives every later error
(B-pretool-refusal-lost-when-identity-raises).

Naming the caller, loading the log and recording the refusal may all fail; the command stays
refused. Driven through the real entry (`ddflow hooks run pre_tool`, a process of its own, with
one step broken from inside) and the lane plugin's door. Forbidden commands are hook INPUT here:
nothing runs them.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from _cli_helpers import run_cli

from ddflow.config import Config
from ddflow.infra.log import EventLog
from ddflow.services import forbidden as FB
from ddflow.services import gate_kill_guard as GK
from ddflow.services.gates import running as R
from ddflow.services.swarm import lanehooks_check as CK

ROOT = Path(__file__).resolve().parents[1]

#: Runs the CLI with the step named by TEST_BREAK raising an error no guard expects.
BREAKER = """
import os, sys
class Broken(Exception):
    pass
def broken(*a, **k):
    raise Broken("broken by the test")
from ddflow.surfaces import cli, context
from ddflow.infra.log import EventLog
from ddflow.services import forbidden, gate_kill_guard, identity
from ddflow.services.swarm import lanehooks_check
where = {
    "name": (identity, "_aliased"),
    "declared": (context.harness_identity, "declared"),
    "log": (EventLog, "read_all"),
    "append": (EventLog, "append"),
    "record": (forbidden, "record"),
    "gates": (context.surf, "load_gates"),
    "lease": (lanehooks_check, "verdict"),
    "gate-kill": (gate_kill_guard, "live_target"),
    "discard": (forbidden, "_discard_refusal"),
}
if os.environ.get("TEST_BREAK"):
    setattr(*where[os.environ["TEST_BREAK"]], broken)
sys.exit(cli.main(sys.argv[1:]))
"""


def _hook(
    repo: Path, cwd: Path, tool: str, args: dict, *, broken: str = "", harness: str = "claude",
    env: dict | None = None, words: tuple[str, ...] = (),
):  # fmt: skip
    """(exit, stdout, stderr) of one pre-tool hook run standing in ``cwd``."""
    drop = ("DDFLOW_AGENT", "DDFLOW_TOKEN", "VIRTUAL_ENV", FB.ENV_ALLOW)
    full = {k: v for k, v in os.environ.items() if k not in drop}
    full |= {"PYTHONPATH": str(ROOT), "TEST_BREAK": broken, **(env or {})}
    payload = {"session_id": "s-1", "cwd": str(cwd), "tool_name": tool, "tool_input": args}
    p = subprocess.run(
        [sys.executable, "-c", BREAKER, "--repo", str(repo), *words,
         "hooks", "run", "pre_tool", "--harness", harness],
        capture_output=True, text=True, cwd=cwd, env=full, input=json.dumps(payload), timeout=300,
    )  # fmt: skip
    return p.returncode, p.stdout, p.stderr


def _denied(stdout: str) -> str:
    if not stdout.strip():
        return ""
    out = json.loads(stdout)["hookSpecificOutput"]
    return out["permissionDecisionReason"] if out.get("permissionDecision") == "deny" else ""


@pytest.fixture
def proj(repo, monkeypatch):
    for name in ("DDFLOW_AGENT", FB.ENV_ALLOW):
        monkeypatch.delenv(name, raising=False)
    assert run_cli(repo, "init")[0] == 0
    code, out, err = run_cli(repo, "task", "add", "L-1", "--title", "L-1", "--globs", "L-1/*")
    assert code == 0, out + err
    return repo


@pytest.fixture
def tree(proj):
    code, out, err = run_cli(proj, "claim", "L-1", agent="lane-a")
    assert code == 0, out + err
    return proj / ".ddflow" / "worktrees" / "L-1"


# -- the forbidden list, whatever breaks ----------------------------------------------------


@pytest.mark.parametrize("broken", ["name", "declared", "log", "append", "record", "gates"])
@pytest.mark.parametrize("named", [False, True], ids=["unnamed", "named"])
def test_a_forbidden_command_is_refused_whatever_breaks(proj, broken, named):
    env = {"DDFLOW_AGENT": "lane-a"} if named else None
    code, out, err = _hook(proj, proj, "Bash", {"command": "git push"}, broken=broken, env=env)
    assert code == 0, out + err
    assert "git push" in _denied(out), (broken, out, err)


def test_a_forbidden_command_is_refused_to_a_caller_whose_token_is_refused(proj):
    """No fault injected: a token this project never issued stops the CLI before the hook runs."""
    env = {"DDFLOW_TOKEN": "not-a-token"}
    code, out, err = _hook(proj, proj, "Bash", {"command": "git push"}, env=env)
    assert code == 0 and "git push" in _denied(out), out + err


@pytest.mark.parametrize("broken", ["name", "gates"])
def test_an_exit_code_harness_still_gets_its_exit_two(proj, broken):
    """Windsurf's reply is the exit code alone, on both routes to the refusal."""
    env = {k: v for k, v in os.environ.items() if k not in ("DDFLOW_AGENT", FB.ENV_ALLOW)}
    env |= {"PYTHONPATH": str(ROOT), "TEST_BREAK": broken}
    payload = {
        "agent_action_name": "pre_run_command",
        "trajectory_id": "tr1",
        "tool_info": {"command_line": "git push", "cwd": str(proj)},
    }
    p = subprocess.run(
        [sys.executable, "-c", BREAKER, "--repo", str(proj),
         "hooks", "run", "pre_tool", "--harness", "windsurf"],
        capture_output=True, text=True, cwd=proj, env=env, input=json.dumps(payload), timeout=300,
    )  # fmt: skip
    assert p.returncode == 2 and "git push" in p.stderr, p.stdout + p.stderr


# -- every other guard ----------------------------------------------------------------------


@pytest.mark.parametrize(
    "command",
    [
        "git reset --hard",  # an @primary entry
        "git checkout -- .",  # discards uncommitted event lines
        "mv .ddflow/events elsewhere",  # a path under .ddflow
        "pytest -q",  # the whole suite
    ],
)
def test_each_command_guard_holds_when_the_caller_cannot_be_named(proj, command):
    code, out, err = _hook(proj, proj, "Bash", {"command": command}, broken="name")
    assert code == 0 and _denied(out), out + err


def test_the_shared_venv_guard_holds_when_the_caller_cannot_be_named(proj, tree):
    env = {"VIRTUAL_ENV": str(proj / ".venv")}
    run = {"command": "uv pip install -e ."}
    _code, out, err = _hook(proj, tree, "Bash", run, broken="name", env=env)
    assert "shared .venv" in _denied(out), out + err


def test_the_gate_kill_guard_holds_when_the_caller_cannot_be_named(proj):
    m = R.mark_started(proj, "T1", "unit_tests")  # this test's own process stands in for the run
    assert m is not None
    try:
        run = {"command": f"kill {os.getpid()}"}
        _code, out, err = _hook(proj, proj, "Bash", run, broken="name")
    finally:
        R.clear_started(m)
    assert "live gate run" in _denied(out), out + err


# -- one guard failing does not silence another ---------------------------------------------

#: A shell call that names a file too: the lease check judges it before the command check.
BOTH = {"command": "git push", "file_path": "L-1/a"}


@pytest.mark.parametrize("broken", ["name", "lease"])
def test_the_command_check_runs_when_the_lease_check_cannot(proj, broken):
    _code, out, err = _hook(proj, proj, "Bash", BOTH, broken=broken)
    assert "git push" in _denied(out), out + err


def test_the_lease_check_refuses_when_the_command_check_cannot(proj, tree):
    args = {"command": "ls", "file_path": str(tree / "L-2/a")}
    _code, out, err = _hook(proj, tree, "Bash", args, broken="discard")
    assert "outside the item's lease globs" in _denied(out), out + err


def test_a_guard_that_fails_on_one_command_leaves_the_rest_of_the_line_judged(proj):
    run = {"command": "ls; git push"}
    _code, out, err = _hook(proj, proj, "Bash", run, broken="discard")
    assert "git push" in _denied(out), out + err


def test_a_guard_that_fails_leaves_the_other_guards_of_its_command(monkeypatch, tmp_path):
    def broken(*_a, **_k):
        raise ValueError("no registry")

    monkeypatch.setattr(FB, "_discard_refusal", broken)
    monkeypatch.setattr(GK, "live_target", broken)
    refusal = FB.check("pytest -q", Config(), cwd=tmp_path, env={})
    assert refusal is not None and refusal.whole_suite


# -- what stays as it was -------------------------------------------------------------------


@pytest.mark.parametrize("broken", ["name", "log", "append", "record"])
def test_an_allowed_command_is_untouched_by_the_same_errors(proj, broken):
    assert _hook(proj, proj, "Bash", {"command": "ls"}, broken=broken) == (0, "", "")


def test_a_check_that_cannot_run_still_allows_and_says_so(proj, tree):
    """Not this fix's to change: with no refusal reached, an error is reported and allowed."""
    write = {"file_path": str(tree / "L-1/a")}
    code, out, err = _hook(proj, tree, "Write", write, broken="name")
    assert (code, out) == (0, "") and "Broken: broken by the test" in err
    code, out, err = _hook(proj, proj, "Bash", {"command": "ls"}, broken="discard")
    assert (code, out) == (0, "") and "Broken: broken by the test" in err


def test_a_context_that_cannot_be_built_still_fails_an_allowed_command(proj):
    env = {"DDFLOW_TOKEN": "not-a-token"}
    code, out, err = _hook(proj, proj, "Bash", {"command": "ls"}, env=env)
    assert code != 0 and not out and "token" in err.lower()


def test_an_unrecorded_refusal_says_why_it_was_not_recorded(proj):
    _code, out, err = _hook(proj, proj, "Bash", {"command": "git push"}, broken="name")
    assert "not recorded: Broken" in err and "not recorded" not in _denied(out)


def test_a_recorded_refusal_is_recorded_once(proj):
    _code, out, _err = _hook(proj, proj, "Bash", {"command": "git push"})
    notes = [
        e for e in EventLog(proj).read_all()
        if e.kind == "session.note" and "Refused `git push`" in str(e.data.get("text"))
    ]  # fmt: skip
    assert _denied(out) and len(notes) == 1


# -- a write the lease check could not judge (B-pretool-drops-not-checked-note) --------------


def test_a_write_the_lease_check_could_not_judge_says_so(proj, tree):
    """Allowed by design; what was missing is the sentence that nothing was checked."""
    snapshot = proj / ".ddflow" / "local" / "lease-snapshot.json"
    assert snapshot.is_file()
    snapshot.write_text(
        '{"schema": 99, "data": {"leases": {}}}'
    )  # a torn one is rebuilt; a newer one is left
    write = {"file_path": str(tree / "L-2/a")}
    code, out, err = _hook(proj, tree, "Write", write)
    assert (code, out) == (0, "") and "not checked here" in err, out + err


# -- the lane plugin's door -----------------------------------------------------------------


def _lane(tmp_path, monkeypatch, capsys, args: dict):
    payload = {"tool_name": "bash", "tool_input": args, "cwd": str(tmp_path)}
    monkeypatch.delenv(FB.ENV_ALLOW, raising=False)
    monkeypatch.setattr("sys.stdin", SimpleNamespace(read=lambda: json.dumps(payload)))
    code = CK.main(["--repo", str(tmp_path), "--agent", "lane-x"])
    return code, capsys.readouterr().err


class Unexpected(Exception):
    """None of the classes the door names."""


@pytest.mark.parametrize("error", [OSError, Unexpected])
def test_the_lane_door_judges_the_command_when_the_lease_check_fails(
    tmp_path, monkeypatch, capsys, error
):
    def broken(*_a, **_k):
        raise error("no snapshot")

    monkeypatch.setattr(CK, "verdict", broken)
    code, err = _lane(tmp_path, monkeypatch, capsys, BOTH)
    assert code == CK.REFUSE and "git push" in err


def test_the_lane_door_keeps_a_refusal_whatever_recording_raises(tmp_path, monkeypatch, capsys):
    def broken(*_a, **_k):
        raise Unexpected("no log")

    monkeypatch.setattr(FB, "record", broken)
    code, err = _lane(tmp_path, monkeypatch, capsys, {"command": "git push"})
    assert code == CK.REFUSE and "not recorded: Unexpected" in err


def test_the_lane_door_still_allows_what_no_check_refused(tmp_path, monkeypatch, capsys):
    def broken(*_a, **_k):
        raise OSError("no snapshot")

    monkeypatch.setattr(CK, "verdict", broken)
    args = {"command": "ls", "file_path": "a"}
    assert _lane(tmp_path, monkeypatch, capsys, args) == (0, CK.NOTE_CRASH + "\n")
