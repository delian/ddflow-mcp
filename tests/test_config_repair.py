"""One value a config file cannot hold stopped every command, `ddflow config` with it: the write that
would repair it (B-invalid-config-blocks-config-repair). An agent had no way out at all, since the config
guard refuses to edit the file by hand and names `ddflow config`."""

from __future__ import annotations

import json

import pytest
from conftest import run_cli

from ddflow import api
from ddflow.config import Config, InvalidValue, repairing
from ddflow.config import _core as CORE
from ddflow.config._repair import leave_out
from ddflow.services import approval as AP
from ddflow.surfaces import mcp

OK, FAILED, REFUSED = 0, 1, 3
BAD = {
    "below the minimum": ("lease", "ttl_s = -5", "lease.ttl_s", "600"),
    "no number": ("lease", 'ttl_s = "ten"', "lease.ttl_s", "600"),
    "no boolean": ("worktree", 'enabled = "maybe"', "worktree.enabled", "true"),
}


@pytest.fixture(autouse=True)
def _a_person(monkeypatch):
    for var in ("DDFLOW_AGENT", *AP.HARNESS_MARKERS):
        monkeypatch.delenv(var, raising=False)


@pytest.fixture
def broken(repo):
    """`broken(text, layer)`: that text in the committed or the machine-local file."""
    assert run_cli(repo, "init")[0] == OK

    def write(text: str, layer: str = "file"):
        path = repo / ".ddflow" / ("config.toml" if layer == "file" else "local/config.toml")
        path.parent.mkdir(exist_ok=True)
        path.write_text(text, "utf-8")
        return path

    return write


@pytest.mark.parametrize("layer", ["file", "local"])
@pytest.mark.parametrize("case", BAD)
def test_the_write_that_repairs_a_value_works(repo, broken, case, layer):
    sec, line, key, value = BAD[case]
    path = broken(f"[{sec}]\n{line}\n", layer)
    extra = ["--local"] if layer == "local" else []
    code, out, err = run_cli(repo, "config", key, value, *extra)
    assert code == OK, out + err
    assert line not in path.read_text("utf-8")
    code, out, err = run_cli(repo, "status")
    assert "invalid" not in err and code != FAILED, err


@pytest.mark.parametrize("layer", ["file", "local"])
def test_every_other_command_still_refuses_and_names_the_way_out(repo, broken, layer):
    broken("[lease]\nttl_s = -5\n", layer)
    code, _out, err = run_cli(repo, "status")
    assert code == FAILED and "lease.ttl_s = -5" in err
    way = "ddflow config lease.ttl_s VALUE" + (" --local" if layer == "local" else "")
    assert f"`{way}`" in err


@pytest.mark.parametrize("own_code", [False, True])
def test_a_table_of_the_export_settings_is_repaired_too(repo, broken, monkeypatch, own_code):
    """The checkout ddflow itself runs from reads its file strictly; others skip such a table."""
    monkeypatch.setattr(CORE, "_is_code_tree", lambda _root: own_code)
    path = broken('[export.roadmap]\nmode = "sideways"\n')
    out = api.configure(repo, api.ConfigEdit(set="export.roadmap.mode", value="whole"))
    assert out.exit == OK, out.reason
    assert 'mode = "whole"' in path.read_text("utf-8")


@pytest.mark.parametrize("verbs", ['{ all = ["*"] }', "7", '"no table"'])
def test_a_setting_the_committed_file_may_not_hold_is_refused_as_before(repo, broken, verbs):
    """Whatever its value: also one of the wrong type."""
    text = f"[agent]\ncapability_verbs = {verbs}\n"
    broken(text)
    for words in (["status"], ["config", "lease.ttl_s", "600"]):
        code, _out, err = run_cli(repo, *words)
        assert code == FAILED and "operator-only" in err and "Repair it" not in err, err


def test_two_bad_values_are_repaired_one_after_the_other(repo, broken):
    path = broken('[lease]\nttl_s = -5\n\n[worktree]\nenabled = "maybe"\n')
    assert run_cli(repo, "config", "lease.ttl_s", "600")[0] == OK
    assert 'enabled = "maybe"' in path.read_text("utf-8"), "what was not written stays as it is"
    assert run_cli(repo, "status")[0] == FAILED
    assert run_cli(repo, "config", "worktree.enabled", "true")[0] == OK
    assert run_cli(repo, "status")[0] != FAILED


def test_a_repair_with_another_bad_value_is_refused(repo, broken):
    path = broken("[lease]\nttl_s = -5\n")
    code, _out, err = run_cli(repo, "config", "lease.ttl_s", "-7")
    assert code == REFUSED and "lease.ttl_s = -7" in err
    assert path.read_text("utf-8") == "[lease]\nttl_s = -5\n"


def test_reading_shows_the_bad_value_as_not_in_effect(repo, broken):
    broken("[lease]\nttl_s = -5\n")
    code, out, err = run_cli(repo, "config", "lease.ttl_s")
    assert code == OK and "[default]" in out
    assert "lease.ttl_s = -5" in err


def test_an_agents_repair_meets_the_guards_of_every_write(repo, broken):
    """What only the operator may loosen is not loosened by calling it a repair."""
    path = broken("[review]\nmax_rounds = -5\n")
    code, _out, err = run_cli(repo, "config", "review.max_rounds", "99", agent="bot")
    whole = run_cli(repo, "config", "review.max_rounds", "3")
    assert code == REFUSED and "approval" in err, err
    assert whole[0] == OK and "max_rounds = 3" in path.read_text("utf-8")


def test_a_server_repairs_it_as_well(repo, broken):
    path = broken("[lease]\nttl_s = -5\n")
    call = {"name": "ddflow_configure", "arguments": {"set": "lease.ttl_s", "value": "600"}}
    got = mcp.Server(repo).handle(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": call}
    )["result"]
    assert not got.get("isError"), json.dumps(got)[:600]
    assert "ttl_s = 600" in path.read_text("utf-8")


@pytest.mark.parametrize("on", [False, True])
def test_a_bad_environment_value_is_refused_and_names_its_variable(repo, on):
    """No file holds it, so no write repairs it."""
    env = {"DDFLOW_REVIEW_MAX_ROUNDS": "-5"}
    with repairing(on), pytest.raises(InvalidValue, match="correct DDFLOW_REVIEW_MAX_ROUNDS"):
        Config.load(repo, env=env)


def test_only_what_a_judged_text_keeps_is_left_out_beside_a_files_values():
    with repairing():
        leave_out(InvalidValue("bad"), "a.b", "check", True)
        for source, kept in (("env", True), ("env", False), ("check", False)):
            with pytest.raises(InvalidValue):
                leave_out(InvalidValue("bad"), "a.b", source, kept)
