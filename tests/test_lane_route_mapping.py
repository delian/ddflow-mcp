"""fix-B7921b946e6: a lane hands the route's key and endpoint to the agent under the agent's OWN names.

Before the fix a generic lane passed the key only under the ROUTE's variable name and the endpoint only
through `[headless].base_url_flag`, so codex, gemini, copilot, qwen and claude could not authenticate
on a ddflow route and the endpoint was dropped without a word. Now the descriptor says, as data, which
variables the agent reads (`[headless].key_env`, `base_url_env`, `lane_env`) or which home-config
settings carry them (`[mcp].config_route`, codex). The key travels by variable NAME only (read live at
launch, never written into a file); a route endpoint nothing can carry is refused.

Nothing real runs: a fake binary records every environment variable NAME it got, the values of the
names under test, and the lane home's config file.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_lane_launch_generic import CLAUDE, SECRET, _env, descriptor, request, tpl, tree  # noqa: F401

from ddflow.adapters import toml as TOML
from ddflow.services.lanes import launch as LN
from ddflow.services.lanes import opencode as OC
from ddflow.services.lanes import prepare as PR

# ruff: noqa: F811

ROUTE_KEY = "LAN_ENDPOINT_KEY"  # the example route's own key variable
ROUTE_URL = "http://ENDPOINT-HOST:8000/v1"

FAKE = """#!{py}
import json, os, sys
env = dict(os.environ)
home_cfg = {home_cfg!r}
cfg = None
for var, rel in home_cfg:
    base = env.get(var, "")
    p = os.path.join(base, rel)
    if base and os.path.exists(p):
        cfg = open(p).read()
json.dump({{"names": sorted(env), "values": {{k: env.get(k) for k in {watch!r}}},
           "secret_in": sorted(k for k, v in env.items() if v == {secret!r}),
           "config": cfg, "argv": sys.argv[1:]}}, open({rec!r}, "w"))
sys.stdin.read()
"""

#: harness -> (the key variables it must get, the endpoint variable, fixed values, home config file)
CASES = {
    "gemini": (
        ("GEMINI_API_KEY",),
        "GOOGLE_GEMINI_BASE_URL",
        {},
        ("GEMINI_CLI_HOME", ".gemini/settings.json"),
    ),
    "copilot": (
        ("COPILOT_PROVIDER_API_KEY",),
        "COPILOT_PROVIDER_BASE_URL",
        {"COPILOT_PROVIDER_TYPE": "openai"},
        ("COPILOT_HOME", "mcp-config.json"),
    ),
    "qwen": (("OPENAI_API_KEY",), "OPENAI_BASE_URL", {}, ("QWEN_HOME", "settings.json")),
    "claude": (("ANTHROPIC_API_KEY",), "ANTHROPIC_BASE_URL", {}, ("HOME", ".nothing")),
    "codex": (("CODEX_API_KEY",), "", {}, ("CODEX_HOME", "config.toml")),
}


def fake(tmp_path, harness: str, watch: tuple[str, ...], home_cfg) -> OC.Binary:
    d = tmp_path / "rbin"
    d.mkdir(exist_ok=True)
    p = d / harness
    p.write_text(
        FAKE.format(
            py=sys.executable, rec=str(tmp_path / "rrecord.json"), watch=list(watch),
            secret=SECRET, home_cfg=[list(home_cfg)],
        )
    )  # fmt: skip
    p.chmod(0o755)
    return OC.Binary(harness, str(p), "fake", True)


def launch(tmp_path, tree, harness: str, watch: tuple[str, ...], home_cfg):
    r = LN.launch(
        request(
            tmp_path,
            tree,
            t=tpl(harness=harness, name="rt"),
            binary=fake(tmp_path, harness, watch, home_cfg),
        )
    )
    assert isinstance(r, LN.Launched), r
    list(r.driver.events(r.handle, idle_s=10))
    seen = json.loads((tmp_path / "rrecord.json").read_text())
    r.driver.stop(r.handle)
    r.release()
    PR.resolve(harness, tree[0]).cleanup(tree[2])
    return seen


@pytest.mark.parametrize("harness", sorted(CASES))
def test_the_agent_gets_the_route_key_under_its_own_names_and_nowhere_else(tmp_path, tree, harness):
    keys, url_env, fixed, home_cfg = CASES[harness]
    watch = (*keys, url_env, ROUTE_KEY, *fixed) if url_env else (*keys, ROUTE_KEY, *fixed)
    seen = launch(tmp_path, tree, harness, tuple(watch), home_cfg)
    for k in keys:
        assert seen["values"][k] == SECRET, (harness, k)
    # the route's own variable name is not handed over, and no other variable carries the key
    assert ROUTE_KEY not in seen["names"], harness
    assert seen["secret_in"] == sorted(keys), harness
    if url_env:
        assert seen["values"][url_env] == ROUTE_URL, harness
    for k, v in fixed.items():
        assert seen["values"][k] == v, (harness, k)
    if seen["config"] is not None:
        assert SECRET not in seen["config"], harness  # the key never lands in a file


def test_codex_gets_the_route_through_its_home_config_by_name(tmp_path, tree):
    keys, _url_env, _fixed, home_cfg = CASES["codex"]
    seen = launch(tmp_path, tree, "codex", (*keys, ROUTE_KEY), home_cfg)
    cfg = TOML.DEFAULT.loads(seen["config"])
    provider = cfg["model_provider"]
    entry = cfg["model_providers"][provider]
    assert entry["base_url"] == ROUTE_URL
    assert entry["env_key"] == "CODEX_API_KEY"  # the NAME of the variable, never its value
    assert entry["wire_api"] == "responses"
    assert list(cfg["mcp_servers"]) == ["ddflow"]
    assert SECRET not in seen["config"]


def test_a_route_endpoint_nothing_can_carry_is_refused_not_dropped(tmp_path, tree):
    repo, _, _ = tree
    bare = CLAUDE.replace('base_url_env = "ANTHROPIC_BASE_URL"\n', "")
    assert bare != CLAUDE
    descriptor(
        repo, bare
    )  # the claude-shaped override with no base_url_flag, base_url_env or config_route
    r = LN.launch(request(tmp_path, tree, t=tpl(harness="claude", name="rt")))
    assert not isinstance(r, LN.Launched)
    text = str(getattr(r, "detail", r))
    assert "base_url_env" in text and "endpoint" in text
    # the address is local-layer data: the refusal is stored in the lane's end record
    assert "lan-vllm" in text and "http" not in text, text


def test_a_keyless_route_names_no_credential_variable_in_codex_config(tmp_path, tree):
    from ddflow.services import modelreg

    (tmp_path / "models.toml").write_text(
        "[route.lan-vllm]\n"
        f'endpoint = {{ v = {{ kind = "openai", base_url = "{ROUTE_URL}", model = "m", '
        'api_key_env = "" }, s = "verified", d = "2026-10-30" }\n'
    )
    r = LN.launch(
        request(
            tmp_path,
            tree,
            t=tpl(harness="codex", name="rt"),
            cat=modelreg.load(local_dir=tmp_path),
            binary=fake(tmp_path, "codex", ("CODEX_API_KEY",), CASES["codex"][3]),
        )
    )
    assert isinstance(r, LN.Launched), r
    list(r.driver.events(r.handle, idle_s=10))
    seen = json.loads((tmp_path / "rrecord.json").read_text())
    r.driver.stop(r.handle)
    r.release()
    PR.resolve("codex", tree[0]).cleanup(tree[2])
    cfg = TOML.DEFAULT.loads(seen["config"])
    entry = cfg["model_providers"][cfg["model_provider"]]
    assert entry["base_url"] == ROUTE_URL
    assert "env_key" not in entry, entry  # nothing hands that variable over
    assert seen["values"]["CODEX_API_KEY"] is None


def test_a_setting_mixing_the_endpoint_with_an_absent_key_is_refused_not_dropped():
    from types import SimpleNamespace

    from ddflow.services.lanes import home_config as HC

    mcp = SimpleNamespace(
        config_key="mcp_servers",
        config_settings={},
        config_route={"gw.url": "{base_url}#{key_env}"},
    )
    with pytest.raises(HC.HomeConfigError, match="no value"):
        HC.document(mcp, {}, route={"base_url": ROUTE_URL, "key_env": None})


def test_a_descriptor_without_key_env_keeps_the_route_name(tmp_path, tree):
    repo, _, _ = tree
    descriptor(repo)  # the claude-shaped override: base_url_env, no key_env
    seen = launch(tmp_path, tree, "claude", (ROUTE_KEY, "ANTHROPIC_BASE_URL"), ("HOME", ".nothing"))
    assert seen["values"][ROUTE_KEY] == SECRET  # unchanged behaviour when the agent names none
    assert seen["values"]["ANTHROPIC_BASE_URL"] == ROUTE_URL


def test_an_argv_only_base_url_slot_is_filled_with_the_route_endpoint(tmp_path, tree):
    repo, _, _ = tree
    text = CLAUDE.replace('base_url_env = "ANTHROPIC_BASE_URL"\n', "").replace(
        'argv = ["claude", "-p"]', 'argv = ["claude", "-p", "--endpoint", "{{base_url}}"]'
    )
    descriptor(repo, text)
    seen = launch(tmp_path, tree, "claude", (ROUTE_KEY,), ("HOME", ".nothing"))
    a = seen["argv"]
    assert a[a.index("--endpoint") + 1] == ROUTE_URL  # the slot is filled, not left as text


@pytest.mark.parametrize(
    "line, word",
    [
        ('key_env = "HOME"', "key_env"),  # a bare string is not a list of names
        ('base_url_env = "CODEX_HOME"', "home_env"),  # would be overwritten by the home dir
    ],
)
def test_a_route_variable_that_cannot_work_is_refused_when_the_descriptor_loads(line, word):
    import re

    from ddflow.services import harnessreg as HR
    from ddflow.services.harnessv2 import DescriptorError

    raw = (Path(__file__).resolve().parents[1] / "ddflow/harnesses/codex.toml").read_text("utf-8")
    raw = raw.replace('key_env = ["CODEX_API_KEY"]\n', "", 1)
    raw = raw.replace("[headless]\n", "[headless]\n" + line + "\n", 1)
    raw = raw.replace("{key_env}", "CODEX_API_KEY")  # keep config_route valid without key_env
    raw = re.sub(r'(?ms)^\[facts\."headless\.key_env"\].*?(?=^\[)', "", raw)  # its fact goes too
    with pytest.raises(DescriptorError, match=word):
        HR.parse(raw, "codex")
