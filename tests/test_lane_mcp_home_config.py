"""HR-lane-mcp-inject: a harness with NO MCP launch flag (Hermes registers MCP servers only in a
config file under its own home) is launchable: the descriptor names the config file, its format,
the key that holds the servers and the variable that points the agent at a home, and the lane's
private home gets ddflow's one entry there. All of it is descriptor data; no agent-specific code.

Only the fake agent (tests/fixtures/lane_driver/fake_agent.py) ever runs, behind a wrapper that
records what it saw at launch. Nothing is installed, no real agent and no model is reached.
"""

# ruff: noqa: F811  (the `tree` fixture is imported from test_lane_launch_generic)
from __future__ import annotations

import json
import os
import stat
import sys
from pathlib import Path

import pytest

from ddflow.adapters import toml as TOML
from ddflow.adapters.fakes.yamlio import FakeYamlIo
from ddflow.adapters.yamlio import YamlLibIo
from ddflow.services import harnessreg as HR
from ddflow.services.lane_driver import Result
from ddflow.services.lanes import home_config as HC
from ddflow.services.lanes import launch as LN
from ddflow.services.lanes import opencode as OC
from ddflow.services.lanes import prepare as PR

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_lane_launch_generic import (
    CLAUDE,
    FAKE_AGENT,
    RECORDING,
    SECRET,
    _env,  # noqa: F401  (autouse: git identity, the route key, no inherited agent name)
    descriptor,
    request,
    streams,
    tree,  # noqa: F401  (fixture)
)

HOME_CONFIG = """\
[mcp]
path = ""
shape = "none"
config_file = "config.yaml"
config_format = "yaml"
config_key = "mcp_servers"
home_env = "FAKE_AGENT_HOME"
"""
#: `claude`'s override with the MCP launch flag taken away and the home config given instead.
NO_FLAG = CLAUDE.replace('mcp_flag = "--mcp-config"\n', "").replace(
    '[mcp]\npath = ".mcp.json"\nshape = "mcpServers"\n', HOME_CONFIG
)
#: What the fake agent does at launch: record what it was given, and the config as it READ it.
WRAPPER = """#!{py}
import json, os, sys
if "--version" in sys.argv:
    print("2.1.0"); sys.exit(0)
home = os.environ.get("FAKE_AGENT_HOME")
cfg = os.path.join(home, "config.yaml") if home else ""
json.dump({{"argv": sys.argv[1:], "home": os.environ.get("HOME"), "agent_home": home,
           "config": open(cfg).read() if cfg and os.path.exists(cfg) else None,
           "env_names": sorted(os.environ)}}, open({rec!r}, "w"))
os.execv({py!r}, [{py!r}, {fake!r}, {recording!r}, "--read-stdin"])
"""


def fake_binary(tmp_path) -> OC.Binary:
    d = tmp_path / "homecfg-bin"  # not `bin`: request() writes its own wrapper there
    d.mkdir(exist_ok=True)
    p = d / "claude"
    p.write_text(
        WRAPPER.format(py=sys.executable, rec=str(tmp_path / "record.json"), fake=str(FAKE_AGENT),
                       recording=str(tmp_path / "recording.jsonl"))
    )  # fmt: skip
    p.chmod(0o755)
    (tmp_path / "recording.jsonl").write_text(RECORDING)
    return OC.Binary("claude", str(p), "2.1.0", True)


def _launch(tmp_path, tree, text=NO_FLAG):
    repo, _, _ = tree
    descriptor(repo, text)
    streams(repo)
    return LN.launch(request(tmp_path, tree, binary=fake_binary(tmp_path)))


# --- the falsifier: such a harness is refused at prepare today ---------------------------------


def test_a_harness_with_no_mcp_flag_and_no_home_config_is_still_refused_naming_both_doors(tree):
    repo, _, _ = tree
    descriptor(
        repo, NO_FLAG.replace(HOME_CONFIG, '[mcp]\npath = ".mcp.json"\nshape = "mcpServers"\n')
    )
    why = PR.why_not("claude", repo)
    assert "mcp_flag" in why and "config_file" in why  # the refusal names BOTH ways out


def test_a_home_config_harness_is_launchable_without_an_mcp_flag(tree):
    repo, _, _ = tree
    descriptor(repo, NO_FLAG)
    assert PR.why_not("claude", repo) == ""


def test_the_shipped_hermes_descriptor_is_launchable_by_the_generic_prepare():
    assert PR.why_not("hermes") == ""
    m = HR.get("hermes").mcp
    assert (m.config_file, m.config_format, m.config_key, m.home_env) == (
        "config.yaml", "yaml", "mcp_servers", "HERMES_HOME")  # fmt: skip
    assert HR.get("hermes").headless.mcp_flag == ""  # still no flag: the door is the config file


# --- launch: the config, the private home, the real home --------------------------------------


def test_the_lane_gets_ddflows_one_entry_in_a_private_home_and_the_agent_is_pointed_at_it(
    tmp_path, tree, monkeypatch
):
    real = tmp_path / "real-home"
    real.mkdir()
    monkeypatch.setenv("HOME", str(real))
    repo, wt, home = tree
    r = _launch(tmp_path, tree)
    assert isinstance(r, LN.Launched), r
    list(r.driver.events(r.handle, idle_s=5))
    r.driver.stop(r.handle)
    seen = json.loads((tmp_path / "record.json").read_text())
    # the agent was pointed at a private directory inside the lane's own files, not at HOME
    cfg_dir = Path(seen["agent_home"])
    assert cfg_dir == home / PR.PRIVATE_DIR / HC.HOME_DIR and cfg_dir != Path(seen["home"])
    assert seen["home"] == str(home)  # HOME is the lane's too
    assert "--mcp-config" not in seen["argv"]  # no flag: the config file is the door
    # what the agent READ at launch: ONLY the ddflow server, nothing else
    doc = YamlLibIo().loads(seen["config"])
    assert set(doc) == {"mcp_servers"} and set(doc["mcp_servers"]) == {"ddflow"}
    entry = doc["mcp_servers"]["ddflow"]
    assert "--agent=lane-7" in entry["args"] and str(wt) in entry["args"]  # the lane's WORKTREE
    assert entry["env"] == {"DDFLOW_AGENT": "lane-7"}
    assert SECRET not in seen["config"]  # a key never goes into a file
    # private: 0700 directory, 0600 file; the operator's real home is untouched
    file = cfg_dir / "config.yaml"
    assert stat.S_IMODE(file.stat().st_mode) == 0o600
    assert stat.S_IMODE(cfg_dir.stat().st_mode) == 0o700
    assert list(real.iterdir()) == []
    r.release()
    PR.resolve("claude", repo).cleanup(home)


def test_the_home_config_goes_with_the_lane(tmp_path, tree):
    repo, _, home = tree
    r = _launch(tmp_path, tree)
    assert isinstance(r, LN.Launched), r
    list(r.driver.events(r.handle, idle_s=5))
    r.driver.stop(r.handle)
    r.release()
    assert (home / PR.PRIVATE_DIR / HC.HOME_DIR / "config.yaml").is_file()
    PR.resolve("claude", repo).cleanup(home)
    assert not (home / PR.PRIVATE_DIR).exists()  # the config is removed with the lane's files


def test_a_refused_launch_leaves_no_home_config(tmp_path, tree):
    repo, _, home = tree
    descriptor(repo, NO_FLAG)
    req = request(tmp_path, tree, binary=OC.Binary("claude", "/nonexistent/claude", "1", True))
    assert isinstance(LN.launch(req), LN.Refused)
    assert not (home / PR.PRIVATE_DIR).exists()


def test_an_mcp_flag_harness_is_unchanged_and_writes_no_home_config(tmp_path, tree):
    repo, _, home = tree
    descriptor(repo)  # the stock claude -p descriptor: mcp_flag, no home config
    streams(repo)
    r = LN.launch(request(tmp_path, tree, binary=fake_binary(tmp_path)))
    assert isinstance(r, LN.Launched), r
    list(r.driver.events(r.handle, idle_s=5))
    r.driver.stop(r.handle)
    seen = json.loads((tmp_path / "record.json").read_text())
    assert "--mcp-config" in seen["argv"] and seen["agent_home"] is None
    assert not (home / PR.PRIVATE_DIR / HC.HOME_DIR).exists()
    r.release()
    PR.resolve("claude", repo).cleanup(home)


# --- the allowlist of settings and the formats -------------------------------------------------


def test_only_the_descriptors_allowlisted_settings_join_the_servers_in_the_file(tmp_path, tree):
    settings = (  # doubled braces: the descriptor text goes through str.format
        'config_settings = {{ "memory.enabled" = "false", "limits.turns" = "7", "name" = "lane" }}\n'
    )
    r = _launch(
        tmp_path,
        tree,
        NO_FLAG.replace(
            'home_env = "FAKE_AGENT_HOME"\n', 'home_env = "FAKE_AGENT_HOME"\n' + settings
        ),
    )
    assert isinstance(r, LN.Launched), r
    list(r.driver.events(r.handle, idle_s=5))
    r.driver.stop(r.handle)
    doc = YamlLibIo().loads(json.loads((tmp_path / "record.json").read_text())["config"])
    assert doc["memory"] == {"enabled": False} and doc["limits"] == {"turns": 7}  # typed scalars
    assert doc["name"] == "lane" and set(doc) == {"mcp_servers", "memory", "limits", "name"}
    r.release()
    PR.resolve("claude", tree[0]).cleanup(tree[2])


ENTRY = {"command": "/x/ddflow-mcp", "args": ["--agent=l"], "env": {"DDFLOW_AGENT": "l"}}


def _mcp(**kw) -> HR.Mcp:
    base = {"path": "", "shape": "none", "config_file": "c.yaml", "config_format": "yaml",
            "config_key": "mcp_servers", "home_env": "X_HOME"}  # fmt: skip
    return HR.Mcp(**{**base, **kw})


def test_the_document_nests_the_server_under_a_dotted_key():
    doc = HC.document(_mcp(config_key="a.b"), ENTRY, "ddflow")
    assert doc == {"a": {"b": {"ddflow": ENTRY}}}


def test_the_three_formats_render_what_the_loaders_read_back():
    doc = HC.document(_mcp(), ENTRY, "ddflow")
    assert YamlLibIo().loads(HC.render("yaml", doc, yaml=YamlLibIo())) == doc
    assert json.loads(HC.render("json", doc)) == doc
    assert TOML.DEFAULT.loads(HC.render("toml", doc)) == doc
    assert HC.render("yaml", doc, yaml=FakeYamlIo()).lstrip().startswith("{")  # the port is used


def test_a_setting_cannot_overwrite_the_server_table():
    with pytest.raises(HC.HomeConfigError, match="mcp_servers"):
        HC.document(_mcp(config_settings={"mcp_servers.other": "x"}), ENTRY, "ddflow")


def test_scalar_literals_are_typed_by_one_rule():
    assert [HC.scalar(s) for s in ("true", "false", "7", "007x", "x y", "")] == [
        True, False, 7, "007x", "x y", ""]  # fmt: skip


# --- the descriptor's own checks ---------------------------------------------------------------


def _parse(extra: str) -> HR.Harness:
    base = NO_FLAG.format(rank=999, extra="").replace(
        HOME_CONFIG, '[mcp]\npath = ""\nshape = "none"\n' + extra
    )
    return HR.parse(base, "claude")


@pytest.mark.parametrize(
    ("extra", "message"),
    [
        ('config_file = "c.yaml"\n', "go together"),  # the group is all or nothing
        (HOME_CONFIG.split("\n", 3)[3].replace('"yaml"', '"ini"'), "config_format"),
        (HOME_CONFIG.split("\n", 3)[3].replace('"config.yaml"', '"../x.yaml"'), "config_file"),
        (HOME_CONFIG.split("\n", 3)[3].replace('"config.yaml"', '"/etc/x.yaml"'), "config_file"),
        (HOME_CONFIG.split("\n", 3)[3].replace("FAKE_AGENT_HOME", "home"), "home_env"),
        (HOME_CONFIG.split("\n", 3)[3].replace("FAKE_AGENT_HOME", "HOME"), "home_env"),
        (HOME_CONFIG.split("\n", 3)[3].replace('"mcp_servers"', '"a..b"'), "config_key"),
        ('config_settings = { a = "b" }\n', "config_settings"),  # a setting needs the file
    ],
)
def test_a_bad_home_config_is_refused_when_the_descriptor_loads(extra, message):
    with pytest.raises(HR.DescriptorError, match=message):
        _parse(extra)


def test_the_good_home_config_parses():
    h = _parse(HOME_CONFIG.split("\n", 3)[3])
    assert h.mcp.home_env == "FAKE_AGENT_HOME" and h.mcp.config_format == "yaml"


def test_a_result_is_never_returned_for_a_good_descriptor(tree):
    repo, _, _ = tree
    descriptor(repo, NO_FLAG)
    assert not isinstance(PR.resolve("claude", repo), Result)


def test_every_directory_down_to_a_nested_config_file_is_private(tmp_path):
    """A `config_file` in a subdirectory (`conf/agent/x.yaml`): the directories between the home
    and the file are made 0700 too, not left at the umask."""
    mcp = _mcp(config_file="conf/agent/x.yaml")
    old = os.umask(0o022)
    try:
        home = HC.write(mcp, tmp_path / "base", ENTRY)
    finally:
        os.umask(old)
    dirs = [home, home / "conf", home / "conf" / "agent"]
    assert [stat.S_IMODE(d.stat().st_mode) for d in dirs] == [0o700] * 3
    assert stat.S_IMODE((home / "conf/agent/x.yaml").stat().st_mode) == 0o600
