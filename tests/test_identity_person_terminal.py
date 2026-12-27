"""B317f564e82: a person at their own terminal is the operator for person-only acts.

`ddflow lanes approve <template>` refused the operator with "this command runs under an agent
identity (--agent <host>-<repo>-<hash>)": the name is the TREE-DERIVED default, which nobody
typed. Previously, a declared command with no CLI policy was called with the RESOLVED identity
as its ``agent`` (`cliexec._call`), and `identity.agent_marker` read any name there as an
explicit ``--agent``. No untagged harness declaration was involved: none was on record.
Now `cliexec._call` passes `ctx.requested_agent` for every declared command.

The other half is the security side: every real marker of an agent (``--agent``,
``DDFLOW_AGENT``, a harness's shell variable, the MCP surface, a non-operator token, an
identity a harness above the shell declared) still refuses, and the refusal names where the
identity came from.
"""

from __future__ import annotations

import io
import os
import subprocess
import sys
from pathlib import Path

import marked_ancestors_seam as seam
import pytest
from conftest import run_cli

from ddflow.api import lifecycle as LC
from ddflow.infra import harness_identity as HI
from ddflow.infra.log import EventLog
from ddflow.services import harnessreg as HR
from ddflow.services import identity as ID
from ddflow.services import identity_alias as AL
from ddflow.surfaces import cliexec, declared

ROOT = Path(__file__).resolve().parents[1]

TEMPLATE = (
    '[template.ds]\nharness="kilo"\nroute="r"\nfamily="deepseek"\n'
    "budget_usd=1.0\ntrust=1\nprice_in=1.0\nprice_out=2.0\n"
)


def person_env() -> dict[str, str]:
    """The environment of a person's own terminal: no harness marker, no session variable,
    no declared identity and no token."""
    drop = {"DDFLOW_AGENT", "DDFLOW_TOKEN", *ID.HARNESS_MARKERS, *HR.session_env_vars()}
    env = {k: v for k, v in os.environ.items() if k not in drop and not k.startswith("DDFLOW_")}
    env["PYTHONPATH"] = seam.pythonpath(str(ROOT))
    assert HR.session_fingerprint(env) == ""
    return env


def cli(repo: Path, *argv: str, env: dict[str, str]) -> tuple[int, str, str]:
    p = subprocess.run(
        [sys.executable, "-m", "ddflow", "--repo", str(repo), *argv],
        capture_output=True,
        text=True,
        env=env,
        cwd=str(repo),
        timeout=600,
    )
    return p.returncode, p.stdout, p.stderr


@pytest.fixture
def proj(repo, tmp_path):
    assert run_cli(repo, "init")[0] == 0
    tmp = tmp_path / "lane-templates.toml"
    tmp.write_text(TEMPLATE)
    cfgfile = repo / ".ddflow" / "config.toml"
    cfgfile.write_text(cfgfile.read_text() + f"\n[swarm]\nlaunch_templates_file = '{tmp}'\n")
    return repo


def declare_for(repo: Path, pid: int, name: str, scope: str = "") -> None:
    """A harness identity record keyed to process ``pid``, as `ddflow_identify` leaves one."""
    d = HI._dir(repo)
    assert d is not None
    d.mkdir(exist_ok=True)
    st = HI._stat(pid)
    assert st is not None
    tag = HI.scope_marker(scope) + "\n" if scope else ""
    (d / f"{pid}-{st[2]}").write_text(name + "\n" + tag)


def declare_above(repo: Path, name: str, scope: str = "") -> None:
    """A record keyed to THIS process: every CLI this test starts descends from it."""
    declare_for(repo, os.getpid(), name, scope)


# -- the bug --------------------------------------------------------------------------------


def test_a_person_at_their_own_terminal_approves_a_lane_template(proj):
    code, out, err = cli(proj, "lanes", "approve", "ds", env=person_env())
    assert code == 0, (out, err)
    assert "approved at digest" in out


@pytest.fixture
def bare(monkeypatch):
    """No marker in this process, and the CLI's note restored afterwards."""
    for var in ("DDFLOW_AGENT", *ID.HARNESS_MARKERS):
        monkeypatch.delenv(var, raising=False)
    token = ID._CLI_SELF.set(("", ""))
    yield
    ID._CLI_SELF.reset(token)


def test_the_resolved_identity_is_not_read_as_a_typed_agent(bare):
    """The class, not the one verb: any command handed the invocation's own resolved id as its
    ``agent`` is still a person's, while every other name is an `--agent`."""
    assert ID.agent_marker("host-proj-abc123") == "--agent host-proj-abc123"  # nothing noted
    ID.note_cli_identity("host-proj-abc123", ID.RESOLVED)
    assert ID.agent_marker("host-proj-abc123") == ""
    assert ID.agent_marker("") == ""
    assert ID.agent_marker("impl-x") == "--agent impl-x"
    ID.note_cli_identity("", ID.RESOLVED)  # the caller typed --agent: nothing is exempt
    assert ID.agent_marker("host-proj-abc123") == "--agent host-proj-abc123"


def test_the_resolved_identity_does_not_hide_another_marker(bare, monkeypatch):
    ID.note_cli_identity("host-proj-abc123", ID.RESOLVED)
    with ID.via_mcp():  # a server process's own id, passed on an MCP call
        assert ID.agent_marker("host-proj-abc123") == "the MCP surface"
    assert ID.is_agent("host-proj-abc123", via_mcp=True) == "the MCP surface"
    ID.require_proof()
    try:
        assert ID.agent_marker("host-proj-abc123") == "no operator token presented"
    finally:
        ID._PROOF_REQUIRED.set(False)
    monkeypatch.setenv("DDFLOW_AGENT", "impl-y")
    assert ID.agent_marker("host-proj-abc123") == "DDFLOW_AGENT=impl-y"
    monkeypatch.delenv("DDFLOW_AGENT")
    monkeypatch.setenv(ID.HARNESS_MARKERS[0], "1")
    assert "is set" in ID.agent_marker("host-proj-abc123")


def test_a_declared_identity_is_an_agent_and_says_where_it_came_from(bare):
    ID.note_cli_identity("kilo-lane", ID.DECLARED)
    why = ID.agent_marker("kilo-lane")
    assert "kilo-lane" in why and "ddflow_identify" in why and not why.startswith("--agent")


def test_an_untagged_declaration_of_a_harness_elsewhere_does_not_reach_a_persons_terminal(proj):
    """The operator's situation: agents' untagged declarations are on record, for harness
    processes the person's terminal does not descend from. They name nobody here."""
    other = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"])
    try:
        declare_for(proj, other.pid, "kilo-lane")
        code, out, err = cli(proj, "lanes", "approve", "ds", env=person_env())
    finally:
        other.kill()
        other.wait()
    assert code == 0, (out, err)
    assert "approved at digest" in out


# -- the security side: every real marker still refuses ---------------------------------------


def refused(proj, *argv: str, env: dict[str, str]) -> str:
    code, out, err = cli(proj, *argv, "lanes", "approve", "ds", env=env)
    assert code == 3 and "person's act" in err, (code, out, err)
    return err


def test_an_explicit_agent_flag_is_still_refused(proj):
    env = person_env()
    code, out, err = cli(proj, "--agent", "impl-x", "lanes", "approve", "ds", env=env)
    assert code == 3 and "--agent impl-x" in err, (out, err)


def test_a_typed_agent_that_is_a_live_alias_is_still_refused(proj):
    """`--agent <alias>` is passed as `ctx.requested_agent` (`shell-a`): the caller typed
    `--agent shell-a`, so it is still refused as an agent and names `--agent shell-a`."""
    log = EventLog(proj, "seed")
    log.append("phase.added", "P1", {"title": "p"})
    log.append("task.added", "T1", {"parent": "P1", "title": "T1", "globs": ["t1/*"]})
    assert LC.claim(proj, "T1", agent="lane-a", no_worktree=True).exit == 0
    ok, msg = AL.declare(proj, "T1", "shell-a", by="lane-a")
    assert ok, msg
    code, out, err = cli(proj, "--agent", "shell-a", "lanes", "approve", "ds", env=person_env())
    assert code == 3 and "person's act" in err and "--agent shell-a" in err, (code, out, err)
    granted = [e for e in EventLog(proj, "seed").read_all() if e.kind == "approval.granted"]
    assert granted == []


def test_ddflow_agent_in_the_environment_is_still_refused(proj):
    err = refused(proj, env={**person_env(), "DDFLOW_AGENT": "impl-y"})
    assert "DDFLOW_AGENT=impl-y" in err


@pytest.mark.parametrize("var", ID.HARNESS_MARKERS)
def test_a_harness_shell_marker_is_still_refused(proj, var):
    err = refused(proj, env={**person_env(), var: "1"})
    assert f"{var} is set" in err


def test_the_mcp_surface_is_still_refused(bare):
    assert ID.agent_marker("") == ""
    with ID.via_mcp():
        assert ID.agent_marker("") == "the MCP surface"
    assert ID.is_agent("", via_mcp=True) == "the MCP surface"


def test_a_non_operator_token_is_still_refused(bare):

    class Proof:
        name, role, operator = "lane-1", "agent", False

    with ID.with_credential(Proof()):  # type: ignore[arg-type]
        assert "token lane-1" in ID.agent_marker("")


def test_an_identity_a_harness_above_the_shell_declared_is_refused_and_named_as_declared(proj):
    """A shell under a harness that called `ddflow_identify` is that agent's (Bfad021e8d9), with
    no other marker too: it is refused, and told the name came from a declaration, not from a
    `--agent` nobody typed."""
    declare_above(proj, "kilo-lane")
    err = refused(proj, env=person_env())
    assert "kilo-lane" in err and "ddflow_identify" in err
    assert "--agent kilo-lane" not in err


def test_a_tagged_declaration_names_its_own_session_only(proj):
    var = next(v for v in HR.session_env_vars() if HR.session_fingerprint({v: "s-1"}))
    declare_above(proj, "sess-lane", scope=HR.session_fingerprint({var: "s-1"}))
    err = refused(proj, env={**person_env(), var: "s-1"})
    assert "sess-lane" in err and "ddflow_identify" in err
    # another session, and a shell with none, do not inherit it
    code, out, err = cli(proj, "lanes", "approve", "ds", env={**person_env(), var: "s-2"})
    assert code == 0, (out, err)
    code, out, err = cli(proj, "lanes", "approve", "ds", env=person_env())
    assert code == 0, (out, err)


def test_every_declared_command_receives_requested_agent_not_resolved_id(monkeypatch):
    """Bda481fa782: `cliexec._call` must pass `ctx.requested_agent` (not `ctx.log.agent_id`)
    to every declared command, with or without a `CliPolicy`, so no-policy commands do not
    see a person's resolved id as if the caller had typed `--agent`."""
    from types import SimpleNamespace

    monkeypatch.setattr(sys, "stdin", io.StringIO(""))
    cmds = [c for c in declared.all_commands() if c.call is not None]
    assert cmds
    for requested in ("", "impl-x"):
        for cmd in cmds:
            seen: list[str] = []
            probe = SimpleNamespace(
                cli=cmd.cli,
                wants_called_from=cmd.wants_called_from,
                call=lambda _repo, _args, agent, _seen=seen, **_kw: _seen.append(agent),
            )
            ctx = SimpleNamespace(
                repo="R",
                requested_agent=requested,
                log=SimpleNamespace(agent_id="resolved-id"),
                _start="S",
                called_from="CF",
            )
            cliexec._call(probe, {}, ctx)
            assert seen == [requested], (cmd.path, cmd.cli, seen)
