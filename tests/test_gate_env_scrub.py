"""A gate or CI command does not inherit the caller's identity (B3a8e04ca38).

A shell with `DDFLOW_AGENT` exported ran the project's test command with it, and three
`test_clone_id_recovery` tests that read the caller's identity failed in the gate while
passing without it. `[gates].scrub_env` removes the identity variables from the child's
environment, `[gates].keep_env` / `[ci].keep_env` preserve some.
"""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from conftest import run_cli
from whole_suite_asked import whole_suite_asked  # noqa: F401 -- autouse, by import

from ddflow.config import Config
from ddflow.services import ci as CI
from ddflow.services import gateenv
from ddflow.services import gates as G
from ddflow.services.gateenv import _without_active_venv, child_env

SHOW = 'printf "[%s|%s|%s]" "${DDFLOW_AGENT-unset}" "${DDFLOW_SESSION_ID-unset}" "${KEEPME-unset}"'

SHOW_VENV = 'printf "[%s|%s]" "${VIRTUAL_ENV-unset}" "${VIRTUAL_ENV_PROMPT-unset}"'


def _gate(tmp_path, monkeypatch, cfg=None, **env):
    monkeypatch.setenv("DDFLOW_AGENT", "someone")
    monkeypatch.setenv("DDFLOW_SESSION_ID", "s1")
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    outcome, ev = G.run_command_gate(G.GateDef(id="t", command=SHOW), tmp_path, cfg=cfg)
    assert outcome == "passed", ev
    return ev["tail"]


def test_a_gate_command_does_not_see_the_callers_identity(tmp_path, monkeypatch):
    assert "[unset|unset|unset]" in _gate(tmp_path, monkeypatch)


def test_regression_gate_does_not_inherit_primary_checkout_code_roots(monkeypatch, tmp_path):
    """A scratch/fixed-tree pytest must not import or discover ddflow through the caller's
    primary checkout. Bug B73837f4cf7: PYTHONPATH and DDFLOW_LAUNCH_ROOT made landed
    --fixed/pre-fix checks observe live primary state instead of the isolated scratch tree."""
    primary = tmp_path / "primary"
    primary.mkdir()
    unrelated = tmp_path / "unrelated"
    monkeypatch.delenv("DDFLOW_LAUNCH_ROOT", raising=False)
    monkeypatch.setenv(
        "PYTHONPATH",
        os.pathsep.join(("src", str(primary), str(unrelated))),
    )
    show_roots = 'printf "[%s|%s]" "${PYTHONPATH-unset}" "${DDFLOW_LAUNCH_ROOT-unset}"'
    outcome, ev = G.run_command_gate(
        G.GateDef(id="regression_check", command=show_roots),
        tmp_path,
        code_root=primary,
    )
    assert outcome == "passed", ev
    assert f"[src{os.pathsep}{unrelated}|unset]" in ev["tail"], ev


def test_regression_gate_removes_launch_root(monkeypatch, tmp_path):
    primary = tmp_path / "primary"
    primary.mkdir()
    monkeypatch.setenv("PYTHONPATH", str(primary))
    monkeypatch.setenv("DDFLOW_LAUNCH_ROOT", str(primary))
    show_roots = 'printf "[%s|%s]" "${PYTHONPATH-unset}" "${DDFLOW_LAUNCH_ROOT-unset}"'
    outcome, ev = G.run_command_gate(
        G.GateDef(id="regression_check", command=show_roots),
        tmp_path,
    )
    assert outcome == "passed", ev
    assert "[unset|unset]" in ev["tail"], ev


def test_a_gate_command_does_not_see_the_callers_active_venv(tmp_path, monkeypatch):
    """B682472298e: a shell that activates a venv (the primary checkout's `.venv`, which
    every fleet agent's shell does) hands `VIRTUAL_ENV` to the gate command; a `uv run
    --active` / `pip install -e .` inside a worktree then repoints the shared `.venv`'s
    editable install at the worktree, and the next `ddflow` imports another lane's code."""
    monkeypatch.setenv("VIRTUAL_ENV", str(tmp_path / ".venv"))
    monkeypatch.setenv("VIRTUAL_ENV_PROMPT", "(primary)")
    outcome, ev = G.run_command_gate(G.GateDef(id="t", command=SHOW_VENV), tmp_path)
    assert outcome == "passed", ev
    assert "[unset|unset]" in ev["tail"], ev["tail"]


def test_the_active_venv_scrub_is_case_insensitive_on_a_case_blind_platform(monkeypatch):
    """A Windows environment is case-insensitive and can hand the pin back with any casing;
    there the active-venv variables are matched case-blind so no lowercase variant survives."""
    monkeypatch.setattr(gateenv, "CASE_BLIND_ENV", True)
    out = _without_active_venv(
        {"virtual_env": "/primary/.venv", "Virtual_Env_Prompt": "(primary)", "KEEP": "1"}
    )
    assert out == {"KEEP": "1"}


def test_a_differently_cased_variable_is_data_on_a_case_sensitive_platform(monkeypatch):
    """On POSIX `virtual_env` is not `VIRTUAL_ENV`, nothing reads it, and a caller's own
    variable of that name must reach the gate command untouched."""
    monkeypatch.setattr(gateenv, "CASE_BLIND_ENV", False)
    env = {"virtual_env": "/srv/config", "VIRTUAL_ENV": "/primary/.venv", "KEEP": "1"}
    assert _without_active_venv(env) == {"virtual_env": "/srv/config", "KEEP": "1"}


def test_path_is_left_alone_so_a_bare_python_still_resolves(tmp_path):
    """The activated venv's bin dir is often the only place `python` resolves on a host (no
    system `python`): stripping it left the gate suite's own `python -c ...` commands unable
    to run (9 failures in test_gate_suite_lock / test_gate_command_layer). Only the
    variables go; PATH is byte-for-byte what the caller had."""
    venv_bin = tmp_path / "venv" / "bin"
    venv_bin.mkdir(parents=True)
    py = venv_bin / "python"
    py.write_text("#!/bin/sh\n")
    py.chmod(0o755)
    path = str(venv_bin) + os.pathsep + "/usr/bin"
    out = child_env(Config(), {"VIRTUAL_ENV": str(tmp_path / "venv"), "PATH": path})
    assert out == {"PATH": path}
    assert shutil.which("python", path=out["PATH"]) == str(py)


@pytest.mark.skipif(shutil.which("uv") is None, reason="uv not installed")
def test_a_gate_child_started_in_a_worktree_targets_the_worktrees_own_venv(tmp_path):
    """The ORIGINAL symptom (B682472298e), observed with uv itself: with the primary's venv
    active, uv run in a worktree that has its own `.venv` (`W.isolate_venv` gives it one)
    resolves the PRIMARY's environment, which is what lets `uv pip install -e .` repoint
    the shared editable install; through `child_env` it resolves the worktree's own."""
    uv = shutil.which("uv")
    primary, wt = tmp_path / "primary" / ".venv", tmp_path / "wt"
    wt.mkdir()
    for venv in (primary, wt / ".venv"):
        made = subprocess.run(
            [uv, "venv", "--quiet", "--python", sys.executable, str(venv)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert made.returncode == 0, made.stderr
    ambient = {**os.environ, "VIRTUAL_ENV": str(primary)}
    ambient.pop("VIRTUAL_ENV_PROMPT", None)

    def prefix(env: dict[str, str]) -> str:
        r = subprocess.run(
            [
                uv,
                "run",
                "--no-project",
                "--offline",
                "python",
                "-c",
                "import sys;print(sys.prefix)",
            ],
            cwd=wt,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert r.returncode == 0, r.stderr
        return r.stdout.strip()

    assert Path(prefix(ambient)).resolve() == primary.resolve(), "symptom not reproduced"
    assert Path(prefix(child_env(Config(), ambient))).resolve() == (wt / ".venv").resolve()


def test_a_kept_active_venv_variable_is_still_scrubbed():
    """`keep_env` subtracts a kept name from the scrub set, never from the active-venv safety
    scrub: an explicitly kept `VIRTUAL_ENV` is still dropped, so a worktree's gate cannot
    repoint the shared editable install (B682472298e)."""
    cfg = Config()
    cfg.gates.keep_env = ["VIRTUAL_ENV"]
    out = child_env(cfg, {"VIRTUAL_ENV": "/primary/.venv", "VIRTUAL_ENV_PROMPT": "(primary)"})
    assert "VIRTUAL_ENV" not in out
    assert "VIRTUAL_ENV_PROMPT" not in out


def test_keep_env_preserves_a_scrubbed_variable(tmp_path, monkeypatch):
    cfg = Config()
    cfg.gates.keep_env = ["DDFLOW_AGENT"]
    assert "[someone|unset|unset]" in _gate(tmp_path, monkeypatch, cfg)


def test_scrub_env_removes_a_project_variable(tmp_path, monkeypatch):
    cfg = Config()
    cfg.gates.scrub_env = [*cfg.gates.scrub_env, "KEEPME"]
    assert "[unset|unset|unset]" in _gate(tmp_path, monkeypatch, cfg, KEEPME="x")
    assert "[unset|unset|x]" in _gate(tmp_path, monkeypatch, Config(), KEEPME="x")


def test_the_gates_own_env_still_overrides(tmp_path, monkeypatch):
    monkeypatch.setenv("DDFLOW_AGENT", "someone")
    gdef = G.GateDef(id="t", command=SHOW, env={"DDFLOW_AGENT": "chosen"})
    _, ev = G.run_command_gate(gdef, tmp_path)
    assert "[chosen|" in ev["tail"]


def test_the_ci_command_does_not_see_the_callers_identity(repo, monkeypatch):
    run_cli(repo, "init")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "adopt"], check=True)
    monkeypatch.setenv("DDFLOW_AGENT", "someone")
    cfg = Config.load(repo)
    assert "[unset|" in CI.run(repo, cfg, base="HEAD", command=SHOW).output_tail
    cfg.ci.keep_env = ["DDFLOW_AGENT"]
    assert "[someone|" in CI.run(repo, cfg, base="HEAD", command=SHOW).output_tail


def test_child_env_leaves_everything_else(monkeypatch):
    assert child_env(None, {"A": "1", "DDFLOW_AGENT": "x"}) == {"A": "1"}


def test_a_machine_local_scrub_env_reaches_a_gate_run_in_the_items_worktree(repo, monkeypatch):
    """The local layer is git-ignored, so it is absent from the item's worktree: the gate
    must take the pipeline's resolved config, not re-read the worktree's."""
    import json

    run_cli(repo, "init")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "adopt"], check=True)
    local = repo / ".ddflow" / "local"
    local.mkdir(parents=True, exist_ok=True)
    (local / "config.toml").write_text(
        '[gates]\nscrub_env = ["DDFLOW_AGENT", "DDFLOW_SESSION_ID", "KEEPME"]\n'
    )
    (repo / ".ddflow" / "gates.toml").write_text(f"[gate.unit_tests]\ncommand = {SHOW!r}\n")
    monkeypatch.setenv("KEEPME", "x")
    run_cli(repo, "task", "add", "T1", "--title", "T1 fixture", "--globs", "a.py")
    code, out, err = run_cli(repo, "claim", "T1")
    assert code == 0, (out, err)
    code, out, err = run_cli(repo, "--json", "gate", "run", "T1", "unit_tests")
    assert code == 0, (out, err)
    assert "[unset|unset|unset]" in json.loads(out)["evidence"]["tail"], out


@pytest.mark.parametrize("global_json", [False, True, "between"])
@pytest.mark.parametrize("typed_agent", [False, True])
@pytest.mark.parametrize("gate_agent", [None, "chosen"])
def test_b29b9b538f8_nested_ci_uses_the_typed_agents_temp_lane(
    repo, monkeypatch, typed_agent, global_json, gate_agent
):
    """The nested CLI uses the caller or gate-pinned lane, never configured [agent].id."""
    run_cli(repo, "init")
    probe = (
        "import json,os; from pathlib import Path; "
        "Path(os.environ['PROBE_OUT']).write_text(json.dumps({"
        "'temp':os.environ.get('TMPDIR',''),"
        "'agent':os.environ.get('DDFLOW_AGENT','unset')}))"
    )
    inner = f"{shlex.quote(sys.executable)} -c {shlex.quote(probe)}"
    executable = {(True, None, False): "dd\\flow"}.get(
        (typed_agent, gate_agent, global_json), "ddflow"
    )
    mode = (typed_agent, gate_agent, global_json)
    command_prefix = {(True, "chosen", False): "DDFLOW_AGENT=chosen "}.get(mode, "")
    ci_command = (
        command_prefix
        + {
            False: f"{executable} ci run",
            True: f"{executable} --json ci run",
            "between": f"{executable} ci --json run",
        }[global_json]
        + f" --command {shlex.quote(inner)}"
    )
    if typed_agent or gate_agent:
        (repo / ".ddflow" / "config.toml").write_text(
            '[agent]\nid = "team-agent"\n[gates]\nkeep_env = ["DDFLOW_AGENT"]\n'
        )
    gate_env = {(True, "chosen", False): ""}.get(
        mode, '\nenv = { DDFLOW_AGENT = "chosen" }' if gate_agent else ""
    )
    (repo / ".ddflow" / "gates.toml").write_text(
        f"[gate.ci]\ncommand = {json.dumps(ci_command)}{gate_env}\n"
    )
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "adopt"], check=True)
    run_cli(repo, "task", "add", "T1", "--title", "CI temp identity fixture", "--globs", "a.py")
    code, out, err = run_cli(repo, "claim", "T1", agent="lane-7")
    assert code == 0, (out, err)
    monkeypatch.setenv("DDFLOW_AGENT", "ambient-must-not-leak")
    monkeypatch.setenv("PROBE_OUT", str(repo / "seen.json"))
    tmp_root = repo / ".ddflow" / "local" / "tmp"
    before = {p.name for p in tmp_root.iterdir() if p.is_dir() and p.name != "cache"}

    env = {
        **os.environ,
        "DDFLOW_HOME": str(Path(__file__).resolve().parents[1]),
        "PYTHONPATH": os.pathsep.join(
            filter(None, (os.environ.get("PYTHONPATH"), str(Path(__file__).resolve().parents[1])))
        ),
    }
    argv = [sys.executable, "-m", "ddflow", "--repo", str(repo.resolve())]
    if typed_agent:
        argv += ["--agent", "lane-7"]
    run = subprocess.run(
        [*argv, "--json", "gate", "run", "T1", "ci"],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    code, out, err = run.returncode, run.stdout, run.stderr

    assert code == 0, (out, err)
    output_host = json.loads(out)["evidence"]["output_log_host"]
    expected_host = {
        (False, None): "ambient-must-not-leak",
        (False, "chosen"): "team-agent",
        (True, None): "lane-7",
        (True, "chosen"): "lane-7",
    }[(typed_agent, gate_agent)]
    assert output_host == expected_host
    seen = json.loads((repo / "seen.json").read_text())
    lane = repo.resolve() / ".ddflow" / "local" / "tmp" / (gate_agent or "lane-7")
    expected_agent = {
        (False, None): "unset",
        (False, "chosen"): "chosen",
        (True, None): "ambient-must-not-leak",
        (True, "chosen"): "chosen",
    }[(typed_agent, gate_agent)]
    assert seen == {"temp": str(lane), "agent": expected_agent}, seen
    after = {p.name for p in lane.parent.iterdir() if p.is_dir() and p.name != "cache"}
    expected_outer = {
        (False, None): {"ambient-must-not-leak"},
        (False, "chosen"): {"chosen"},
        (True, None): set(),
        (True, "chosen"): {"chosen"},
    }[(typed_agent, gate_agent)]
    assert after - before == expected_outer


def test_b29b9b538f8_execution_binding_preserves_shell_and_fixed_identity():
    from ddflow.services.gates import runner as R

    configured = 'A=B ddflow ci run --root "$TMPDIR"/*.py'
    assert R._with_ci_caller_argv(configured, "lane / space") == (
        "A=B ddflow --agent='lane / space' ci run --root \"$TMPDIR\"/*.py"
    )
    assert R._with_ci_caller_argv("A=B /opt/ddflow ci run --full", "lane-7") == (
        "A=B /opt/ddflow --agent=lane-7 ci run --full"
    )
    assert R._with_ci_caller_argv("ddflow ci run --agent=config-lane", "lane-7") == (
        "ddflow ci run --agent=config-lane"
    )
    assert R._with_ci_caller_argv("ddflow --json ci run", "lane-7") == (
        "ddflow --agent=lane-7 --json ci run"
    )
    assert R._with_ci_caller_argv("pytest", "lane-7") == "pytest"


@pytest.mark.parametrize(
    ("command", "bound"),
    [
        ("'ddflow' ci run", "'ddflow' --agent=lane-7 ci run"),
        ('"ddflow" ci run', '"ddflow" --agent=lane-7 ci run'),
        ("'/opt/ddflow' ci run", "'/opt/ddflow' --agent=lane-7 ci run"),
        ('"/opt/ddflow" --json ci run', '"/opt/ddflow" --agent=lane-7 --json ci run'),
        ("dd\\flow ci run", "dd\\flow --agent=lane-7 ci run"),
        ('dd""flow ci run', 'dd""flow --agent=lane-7 ci run'),
    ],
)
def test_b29b9b538f8_quoted_executable_receives_the_caller_binding(command, bound):
    from ddflow.services.gates import runner as R

    assert R._with_ci_caller_argv(command, "lane-7") == bound


def test_b29b9b538f8_real_executable_wins_over_a_ddflow_valued_assignment():
    from ddflow.services.gates import runner as R

    assert R._with_ci_caller_argv("DDFLOW_BIN=/opt/ddflow ddflow ci run", "lane-7") == (
        "DDFLOW_BIN=/opt/ddflow ddflow --agent=lane-7 ci run"
    )
    assert R._with_ci_caller_argv("/opt/ddflow/bin/ddflow ci run", "lane-7") == (
        "/opt/ddflow/bin/ddflow --agent=lane-7 ci run"
    )


def test_b29b9b538f8_gate_pinned_agent_env_remains_authoritative():
    from ddflow.services.gates import runner as R

    assert (
        R._with_ci_caller_argv("ddflow ci run", "lane-7", fixed_env={"DDFLOW_AGENT": "chosen"})
        == "ddflow --agent=chosen ci run"
    )
    assert (
        R._with_ci_caller_argv(
            "ddflow --json ci run", "lane-7", fixed_env={"DDFLOW_AGENT": "chosen"}
        )
        == "ddflow --agent=chosen --json ci run"
    )
    assert R._with_ci_caller_argv("DDFLOW_AGENT=chosen ddflow ci run", "lane-7") == (
        "DDFLOW_AGENT=chosen ddflow --agent=chosen ci run"
    )
    assert R._with_ci_caller_argv("env DDFLOW_AGENT=chosen ddflow ci run", "lane-7") == (
        "env DDFLOW_AGENT=chosen ddflow --agent=chosen ci run"
    )
    assert R._with_ci_caller_argv("DDFLOW_AGENT=$HOME ddflow ci run", "lane-7") == (
        "DDFLOW_AGENT=$HOME ddflow ci run"
    )


def test_b29b9b538f8_rejected_compound_shell_is_never_mangled():
    from ddflow.services.gates import runner as R

    for command in (
        "which ddflow && ddflow ci run",
        "ddflow ci run unit 2>&1 | tee -a .ddflow/local/gate.log",
        "cd /repo  # run nested ddflow ci\nddflow ci run",
    ):
        assert not R._runs_nested_ci(command)
        assert R._with_ci_caller_argv(command, "lane-7") == command


def test_b29b9b538f8_explicit_caller_reaches_flake_reruns(tmp_path, monkeypatch):
    """A rerun keeps the first run's resolved caller, not the derived/config identity."""
    from contextlib import nullcontext
    from types import SimpleNamespace

    from ddflow.api.gates import _execute as E

    monkeypatch.setattr(E, "_lease_keeper", lambda *args: None)
    monkeypatch.setattr(E, "_refresh_local_files", lambda *args: [])
    monkeypatch.setattr(E.tmp_scope, "scope_for", lambda *args: nullcontext())
    monkeypatch.setattr(E, "_superseded_run", lambda *args: "")
    monkeypatch.setattr(E.TS, "run_command", lambda *args: "ddflow ci run")
    monkeypatch.setattr(E.FK, "record", lambda *args, **kwargs: 0)
    monkeypatch.setattr(E, "baseline_apply", lambda *args: ("failed", ""))
    monkeypatch.setattr(E.R, "record_measured", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        E,
        "run_watching_git",
        lambda *args: ("failed", {"failed_tests": [{"id": "tests/test_x.py::test_x"}]}),
    )
    reruns = []
    monkeypatch.setattr(
        E.G,
        "run_command_gate",
        lambda *args, **kwargs: reruns.append(kwargs) or ("passed", {"failed_tests": []}),
    )
    E._execute(
        SimpleNamespace(agent_id="operator-token"),
        Config(),
        tmp_path,
        "lane-7",
        SimpleNamespace(id="T1", lease=None),
        "T1",
        "ci",
        gdef=G.GateDef(id="ci", command="ddflow ci run"),
        gates={},
        cwd=tmp_path,
        scope=None,
        forced=False,
        rerun_failed=True,
        started_on="",
        started_at="",
    )
    assert len(reruns) == 1
    assert reruns[0].get("log_host") == "operator-token"
    assert reruns[0].get("nested_caller") == "lane-7"


def test_nested_caller_env_rejects_compound_shell_commands():
    from ddflow.api.gates._execute import _nested_ci_caller_env

    for command in (
        "ddflow ci run ;ddflow item release --force",
        "ddflow ci run ||ddflow item release --force",
        "ddflow ci run |tee out",
        "ddflow ci run |&ddflow item release --force",
        'ddflow ci run --command "$(ddflow item release --force)"',
    ):
        assert _nested_ci_caller_env(G.GateDef(id="ci", command=command), "", "lane-7") is None
    assert (
        _nested_ci_caller_env(
            G.GateDef(id="ci", command="ddflow ci run --command `ddflow item release --force`"),
            "",
            "lane-7",
        )
        is None
    )


def test_b_gate_scrub_author_family_default_child_scrubs_parent_family(tmp_path, monkeypatch):
    """B-gate-scrub-author-family: an explicit caller DDFLOW_AGENT_FAMILY must not leak into
    default gate or CI child environments, while gates.keep_env and ci.keep_env preserve it."""
    show_family = 'printf "[%s]" "${DDFLOW_AGENT_FAMILY-unset}"'
    monkeypatch.setenv("DDFLOW_AGENT_FAMILY", "anthropic")

    assert child_env(Config(), {"DDFLOW_AGENT_FAMILY": "anthropic", "KEEP": "1"}) == {"KEEP": "1"}

    outcome, ev = G.run_command_gate(G.GateDef(id="t", command=show_family), tmp_path)
    assert outcome == "passed", ev
    assert "[unset]" in ev["tail"], ev

    cfg_gate = Config()
    cfg_gate.gates.keep_env = ["DDFLOW_AGENT_FAMILY"]
    outcome, ev = G.run_command_gate(G.GateDef(id="t", command=show_family), tmp_path, cfg=cfg_gate)
    assert outcome == "passed", ev
    assert "[anthropic]" in ev["tail"], ev


def test_b_gate_scrub_author_family_ci_scrubs_and_honors_keep_env(repo, monkeypatch):
    show_family = 'printf "[%s]" "${DDFLOW_AGENT_FAMILY-unset}"'
    run_cli(repo, "init")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "adopt"], check=True)
    monkeypatch.setenv("DDFLOW_AGENT_FAMILY", "anthropic")
    cfg = Config.load(repo)
    assert "[unset]" in CI.run(repo, cfg, base="HEAD", command=show_family).output_tail
    cfg.ci.keep_env = ["DDFLOW_AGENT_FAMILY"]
    assert "[anthropic]" in CI.run(repo, cfg, base="HEAD", command=show_family).output_tail
