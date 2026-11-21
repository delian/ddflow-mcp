"""XA-model-resolve: `ddflow model list` and `ddflow model resolve --harness H --route R [--model M]`.

The one question: what would (harness, route, model) mean for a lane, and how sure is each
answer. The answer comes from the DRV-combine rule over the DRV-model-catalog data; these tests
hold the printed facts, the sources, the key-name presence (never the value), the provider
block shape, and the MCP action on the existing `ddflow_hooks` family.
"""

from __future__ import annotations

import json

import pytest
from _cli_helpers import run_cli

from ddflow.api import model_view as MRS
from ddflow.core import outcome as O

SECRET = "value-set-in-the-environment-for-the-test"
PASTED = "oops this value was pasted by mistake"
LOCAL = """
[sources]
lan-probe = { path = "operator-run probe", note = "what the operator saw" }
[route.lan-vllm]
class = "local"
endpoint = { v = { kind = "openai", base_url = "http://gpu-box.corp.example:8000/v1", api_key_env = "XA_TEST_LAN_KEY", model = "qwen3-test" }, s = "unverified", src = "lan-probe", d = "2026-11-01" }
window = { v = 32768, s = "verified", src = "lan-probe", d = "2026-11-01" }
max_output = { v = 4096, s = "unverified", src = "lan-probe", d = "2026-11-01" }
tool_call = { v = true, s = "unverified", src = "lan-probe", d = "2026-11-01" }
"""


@pytest.fixture
def local(repo):
    d = repo / ".ddflow" / "local"
    d.mkdir(parents=True, exist_ok=True)
    (d / "models.toml").write_text(LOCAL)
    return repo


def _field(out: O.Outcome, key: str) -> dict:
    return next(f for f in out.data["fields"] if f["key"] == key)


def test_cli_model_resolve_is_a_command(local):
    """The falsifier: today `ddflow model resolve ...` is 'invalid choice'."""
    code, out, err = run_cli(local, "model", "resolve", "--harness", "kilo", "--route", "lan-vllm")
    assert "invalid choice" not in err and "is not a command" not in err, err
    assert code == 0, (out, err)
    assert "lan-vllm" in out and "qwen3-test" in out and "kilo" in out


def test_resolve_prints_model_family_window_price_and_a_source_per_fact(local):
    out = MRS.model_resolve(local, "kilo", "lan-vllm")
    assert out.ok
    assert out.data["model"] == "qwen3-test"
    assert out.data["family"] == "qwen" and out.data["vendor"] == "alibaba"
    win = _field(out, "window")
    assert win["value"] == 32768 and win["status"] == "verified"
    assert win["source"] == "lan-probe (operator-run probe)" and win["date"] == "2026-11-01"
    assert win["layer"] == "route"
    # a local route costs nothing per token: a documented zero, the cost class says so
    assert _field(out, "price_in")["value"] == 0
    assert out.data["cost_class"].startswith("free")


def test_an_unverified_fact_is_said_unverified_and_never_used_as_verified(local):
    out = MRS.model_resolve(local, "kilo", "lan-vllm")
    tc = _field(out, "tool_call")
    assert tc["status"] == "unverified" and tc["unknown"] is True
    assert tc["lead"] == {"value": True, "status": "unverified", "layer": "route"}
    assert "unverified" in out.data["message"]
    assert out.data["tool_call"] == "unverified"


def test_a_missing_fact_reads_not_verified(local):
    out = MRS.model_resolve(local, "kilo", "lan-vllm")
    conc = _field(out, "streaming")
    assert conc["value"] is None and conc["status"] == "not verified" and conc["unknown"] is True
    assert conc["source"] == "" and conc["date"] == ""


def test_key_env_name_presence_never_its_value(local, monkeypatch):
    monkeypatch.delenv("XA_TEST_LAN_KEY", raising=False)
    out = MRS.model_resolve(local, "kilo", "lan-vllm")
    key = out.data["key"]
    assert (key["env"], key["present"], key["source"]) == ("XA_TEST_LAN_KEY", False, "")
    monkeypatch.setenv("XA_TEST_LAN_KEY", SECRET)
    out = MRS.model_resolve(local, "kilo", "lan-vllm")
    assert out.data["key"]["present"] is True and out.data["key"]["source"] == "env"
    assert "XA_TEST_LAN_KEY" in out.data["message"]
    blob = json.dumps(out.data, default=str) + out.data["message"]
    assert SECRET not in blob and "environment-for-the-test" not in blob and "value-set" not in blob


def test_the_cli_never_prints_the_key_value(local):
    import os
    import subprocess
    import sys
    from pathlib import Path

    env = {
        **os.environ,
        "XA_TEST_LAN_KEY": SECRET,
        "PYTHONPATH": str(Path(__file__).resolve().parents[1]),
    }
    p = subprocess.run(
        [sys.executable, "-m", "ddflow", "--repo", str(local), "model", "resolve",
         "--harness", "kilo", "--route", "lan-vllm"],
        capture_output=True, text=True, env=env, cwd=str(local),
    )  # fmt: skip
    assert p.returncode == 0, p.stderr
    assert "$XA_TEST_LAN_KEY is set, from the environment" in p.stdout
    for part in ("environment-for-the-test", "value-set"):
        assert part not in p.stdout + p.stderr, part


def test_the_provider_block_shape_is_shown_without_the_address(local):
    out = MRS.model_resolve(local, "kilo", "lan-vllm")
    pb = out.data["provider_block"]
    assert pb["harness"] == "kilo" and pb["file"] == ".config/kilo/kilo.json"
    assert pb["custom_provider"]["status"] == "verified"
    assert pb["custom_provider"]["source"].startswith("kilo-cli-7-8-18")
    block = json.loads(pb["example"])
    assert block["model"] == "ddflow-lan-vllm/qwen3-test"
    prov = block["provider"]["ddflow-lan-vllm"]
    assert prov["options"]["apiKey"] == "{env:XA_TEST_LAN_KEY}"  # a reference, never a value
    assert (
        "gpu-box.corp.example" not in json.dumps(out.data) + out.data["message"]
    )  # the address stays local


def test_a_harness_without_a_private_block_says_so(local):
    out = MRS.model_resolve(local, "claude", "lan-vllm")
    assert out.ok
    assert out.data["provider_block"]["layout"] == "none"
    assert "no private provider block" in out.data["message"]


def test_model_overrides_the_route_default_and_unknown_never_a_neighbour(local):
    out = MRS.model_resolve(local, "kilo", "lan-vllm", model="zzz-no-such-model")
    assert out.ok and out.data["family"] == "unknown" and out.data["model"] == "zzz-no-such-model"
    assert "not verified" in out.data["message"]
    named = MRS.model_resolve(local, "opencode", "deepseek", model="deepseek-flash")
    assert named.data["family"] == "deepseek"
    assert _field(named, "price_in")["value"] == 0.15
    assert named.data["cost_class"].startswith("metered")


def test_refusals_name_what_exists(local):
    bad_route = MRS.model_resolve(local, "kilo", "no-such-route")
    assert bad_route.exit == O.FAIL and "lan-vllm" in bad_route.reason
    bad_harness = MRS.model_resolve(local, "no-such-harness", "lan-vllm")
    assert bad_harness.exit == O.FAIL and "kilo" in bad_harness.reason
    assert MRS.model_resolve(local, "", "lan-vllm").exit == O.FAIL
    assert MRS.model_resolve(local, "kilo", "").exit == O.FAIL


def test_a_route_with_no_model_and_none_given_asks_for_one(local):
    out = MRS.model_resolve(local, "kilo", "together")  # the route names no served model
    assert out.exit == O.FAIL and "--model" in out.reason


def test_model_list_shows_models_routes_and_marks_local_ones(local):
    out = MRS.model_list(local)
    assert out.ok
    ids = {m["id"]: m for m in out.data["models"]}
    assert "deepseek-flash" in ids and ids["deepseek-flash"]["family"] == "deepseek"
    routes = {r["id"]: r for r in out.data["routes"]}
    assert routes["lan-vllm"]["local"] is True and routes["lan-vllm"]["class"] == "local"
    assert routes["deepseek"]["local"] is False
    assert "gpu-box.corp.example" not in json.dumps(out.data) + out.data["message"]
    assert "XA_TEST_LAN_KEY" not in json.dumps(out.data)  # no key names in a list


def test_model_list_filters_by_family_and_refuses_an_unknown_one(local):
    out = MRS.model_list(local, family="deepseek")
    assert {m["id"] for m in out.data["models"]} == {"deepseek-flash", "deepseek-v4-pro"}
    assert all(r["family"] == "deepseek" for r in out.data["routes"])
    assert "deepseek" in {r["id"] for r in out.data["routes"]}
    bad = MRS.model_list(local, family="nope")
    assert bad.exit == O.FAIL and "deepseek" in bad.reason


def test_cli_model_list_and_family_flag(local):
    code, out, err = run_cli(local, "model", "list", "--family", "deepseek")
    assert code == 0, err
    assert "deepseek-flash" in out and "lan-vllm" not in out


def test_the_mcp_action_matches_the_cli_and_lives_on_ddflow_hooks(local):
    from ddflow.surfaces.declared.hooks import BY_TOOL

    cmd = BY_TOOL["ddflow_hooks"]
    out = cmd.call(local, {"action": "model_resolve", "harness": "kilo", "route": "lan-vllm"}, "t")
    assert out.data["model"] == "qwen3-test"
    listing = cmd.call(local, {"action": "model_list", "family": "deepseek"}, "t")
    assert listing.data["models"]
    for action, key in (("model_resolve", "fields"), ("model_list", "models")):
        assert key in cmd.payload({"action": action})
    assert any(p.name == "route" for p in cmd.params)


def test_a_key_value_pasted_into_api_key_env_is_never_printed(repo):
    """`api_key_env` must be a variable NAME; a pasted secret there must not reach the output."""
    d = repo / ".ddflow" / "local"
    d.mkdir(parents=True, exist_ok=True)
    (d / "models.toml").write_text(LOCAL.replace("XA_TEST_LAN_KEY", PASTED))
    out = MRS.model_resolve(repo, "kilo", "lan-vllm")
    assert out.ok
    blob = json.dumps(out.data, default=str) + out.data["message"]
    for part in (PASTED, "pasted by mistake", "oops this"):
        assert part not in blob, part
    assert "not a variable name" in out.data["message"]
    assert out.data["key"]["present"] is False


def test_a_broken_project_harness_descriptor_is_a_refusal_not_a_traceback(repo):
    d = repo / ".ddflow" / "harnesses.d"
    d.mkdir(parents=True, exist_ok=True)
    (d / "broken.toml").write_text("this is = not [valid toml")
    out = MRS.model_resolve(repo, "kilo", "deepseek", model="deepseek-flash")
    assert out.exit == O.FAIL and "harness" in out.reason


def test_cost_class_reads_every_price_not_the_input_price_alone(repo):
    d = repo / ".ddflow" / "local"
    d.mkdir(parents=True, exist_ok=True)
    fact = 'src = "lan-probe", d = "2026-11-01"'
    (d / "models.toml").write_text(
        '[sources]\nlan-probe = { path = "probe" }\n'
        '[model.mixed-1]\nfamily = "qwen"\n'
        f'price_in = {{ v = 0, s = "verified", {fact} }}\n'
        f'price_out = {{ v = 15, s = "verified", {fact} }}\n'
        '[model.half-1]\nfamily = "qwen"\n'
        f'price_in = {{ v = 0, s = "verified", {fact} }}\n'
        '[route.r1]\nclass = "saas"\n'
        'endpoint = { v = { kind = "openai", base_url = "http://h.example/v1", model = "mixed-1" }, '
        f's = "unverified", {fact} }}\n'
    )
    mixed = MRS.model_resolve(repo, "kilo", "r1")
    assert mixed.data["cost_class"].startswith("metered") and "out 15" in mixed.data["cost_class"]
    half = MRS.model_resolve(repo, "kilo", "r1", model="half-1")
    assert half.data["cost_class"].startswith("unknown")  # the output price is not verified
    assert not half.data["cost_class"].startswith("free")


def test_the_route_endpoint_status_is_printed_not_assumed(local):
    out = MRS.model_resolve(local, "kilo", "lan-vllm")
    ep = out.data["endpoint"]
    assert ep["status"] == "unverified" and ep["date"] == "2026-11-01"
    assert "route endpoint (kind, default model): unverified" in out.data["message"]


def test_cli_refusals_print_the_reason_and_exit_1(local):
    code, _out, err = run_cli(local, "model", "resolve", "--harness", "nope", "--route", "lan-vllm")
    assert code == 1 and "no harness 'nope'" in err and "Traceback" not in err
    code, _out, err = run_cli(local, "model", "list", "--family", "nope")
    assert code == 1 and "no family 'nope'" in err and "Traceback" not in err


def test_the_cli_output_never_carries_the_route_address(local):
    code, out, err = run_cli(local, "model", "resolve", "--harness", "kilo", "--route", "lan-vllm")
    assert code == 0 and "gpu-box.corp.example" not in out + err and "ROUTE-BASE-URL" in out


def test_model_list_shows_how_far_a_routes_endpoint_is_trusted(local):
    out = MRS.model_list(local)
    routes = {r["id"]: r for r in out.data["routes"]}
    assert routes["lan-vllm"]["endpoint_status"] == "unverified"
    assert "model qwen3-test (unverified)" in out.data["message"]


def test_a_free_cost_class_says_which_prices_were_not_verified(repo):
    d = repo / ".ddflow" / "local"
    d.mkdir(parents=True, exist_ok=True)
    fact = 'src = "lan-probe", d = "2026-11-01"'
    (d / "models.toml").write_text(
        '[sources]\nlan-probe = { path = "probe" }\n'
        '[model.zero-1]\nfamily = "qwen"\n'
        f'price_in = {{ v = 0, s = "verified", {fact} }}\n'
        f'price_out = {{ v = 0, s = "verified", {fact} }}\n'
        f'price_cache_write = {{ v = 0, s = "unverified", {fact} }}\n'
        '[route.r2]\nclass = "saas"\n'
        'endpoint = { v = { kind = "openai", base_url = "http://h.example/v1", model = "zero-1" }, '
        f's = "unverified", {fact} }}\n'
    )
    out = MRS.model_resolve(repo, "kilo", "r2")
    assert out.data["cost_class"].startswith("free for input and output only")
    assert "cache prices not verified: cache_read, cache_write" in out.data["cost_class"]


@pytest.mark.parametrize("key", ["price_cache_read", "price_cache_write"])
def test_a_verified_nonzero_cache_price_makes_it_metered(repo, key):
    d = repo / ".ddflow" / "local"
    d.mkdir(parents=True, exist_ok=True)
    fact = 'src = "lan-probe", d = "2026-11-01"'
    (d / "models.toml").write_text(
        '[sources]\nlan-probe = { path = "probe" }\n'
        '[model.cw-1]\nfamily = "qwen"\n'
        f'price_in = {{ v = 0, s = "verified", {fact} }}\n'
        f'price_out = {{ v = 0, s = "verified", {fact} }}\n'
        f'{key} = {{ v = 7, s = "verified", {fact} }}\n'
        '[route.r3]\nclass = "saas"\n'
        'endpoint = { v = { kind = "openai", base_url = "http://h.example/v1", model = "cw-1" }, '
        f's = "unverified", {fact} }}\n'
    )
    out = MRS.model_resolve(repo, "kilo", "r3")
    assert out.data["cost_class"].startswith("metered")
    assert f"{key.removeprefix('price_')} 7" in out.data["cost_class"]


def test_the_structured_endpoint_source_is_redacted_too(repo):
    host = "10.9" + ".8.7"  # built here: a private address is not committed as a literal
    d = repo / ".ddflow" / "local"
    d.mkdir(parents=True, exist_ok=True)
    (d / "models.toml").write_text(
        f'[sources]\nlan = {{ url = "http://{host}:8000/probe" }}\n'
        '[route.r4]\nclass = "saas"\n'
        'endpoint = { v = { kind = "openai", base_url = "http://h.example/v1", model = "m" }, '
        's = "unverified", src = "lan", d = "2026-11-01" }\n'
    )
    out = MRS.model_resolve(repo, "kilo", "r4")
    assert out.ok
    assert host not in json.dumps(out.data, default=str) + out.data["message"]


def test_the_cli_takes_model_and_uses_it(local):
    code, out, err = run_cli(
        local, "model", "resolve", "--harness", "kilo", "--route", "lan-vllm",
        "--model", "zzz-no-such-model",
    )  # fmt: skip
    assert code == 0, err
    assert "model zzz-no-such-model" in out and "family unknown" in out and "qwen3-test" not in out


def test_a_key_name_from_an_unverified_endpoint_is_said_to_be_so(local):
    out = MRS.model_resolve(local, "kilo", "lan-vllm")
    assert "comes from a route endpoint that is unverified" in out.data["message"]
    assert out.data["key"]["endpoint_status"] == "unverified"


def test_max_output_is_printed_with_its_status_source_and_date(local):
    out = MRS.model_resolve(local, "kilo", "lan-vllm")
    mo = _field(out, "max_output")
    assert mo["status"] == "unverified" and mo["unknown"] is True
    assert mo["lead"]["value"] == 4096 and mo["date"] == "2026-11-01"
    assert "max_output" in out.data["message"] and "4096" in out.data["message"]


def test_a_key_read_from_a_file_is_not_called_a_set_variable(local, monkeypatch, tmp_path):
    monkeypatch.delenv("XA_TEST_LAN_KEY", raising=False)
    keyfile = tmp_path / "lane.key"
    keyfile.write_text(SECRET + "\n")
    keyfile.chmod(0o600)
    d = local / ".ddflow" / "local"
    (d / "models.toml").write_text(
        LOCAL.replace(
            'model = "qwen3-test" }', f'model = "qwen3-test", api_key_file = "{keyfile}" }}'
        )
    )
    out = MRS.model_resolve(local, "kilo", "lan-vllm")
    assert out.data["key"]["present"] is True and out.data["key"]["source"] == "file"
    assert "is not set; the key is read from the key file" in out.data["message"]
    assert "is set" not in out.data["message"]
    assert SECRET not in out.data["message"] + json.dumps(out.data, default=str)


def test_a_key_file_only_route_is_not_called_an_unset_variable(local, tmp_path):
    keyfile = tmp_path / "only.key"
    keyfile.write_text(SECRET + "\n")
    keyfile.chmod(0o600)
    (local / ".ddflow" / "local" / "models.toml").write_text(
        LOCAL.replace(', api_key_env = "XA_TEST_LAN_KEY"', "").replace(
            'model = "qwen3-test" }', f"model = 'qwen3-test', api_key_file = '{keyfile}' }}"
        )
    )
    out = MRS.model_resolve(local, "kilo", "lan-vllm")
    key = out.data["key"]
    assert key["present"] is True and key["source"] == "file" and key["env"] == ""
    assert "(a key file, no variable named): present" in out.data["message"]
    assert "not set" not in out.data["message"]


def test_a_pasted_value_with_a_key_file_still_reports_the_file_and_never_the_value(repo, tmp_path):
    keyfile = tmp_path / "f.key"
    keyfile.write_text(SECRET + "\n")
    keyfile.chmod(0o600)
    d = repo / ".ddflow" / "local"
    d.mkdir(parents=True, exist_ok=True)
    (d / "models.toml").write_text(
        LOCAL.replace("XA_TEST_LAN_KEY", PASTED).replace(
            'model = "qwen3-test" }', f"model = 'qwen3-test', api_key_file = '{keyfile}' }}"
        )
    )
    out = MRS.model_resolve(repo, "kilo", "lan-vllm")
    blob = out.data["message"] + json.dumps(out.data, default=str)
    assert out.data["key"]["present"] is True and out.data["key"]["invalid"] is True
    assert "a key is available from the key file" in out.data["message"]
    assert PASTED not in blob and SECRET not in blob
    assert out.data["provider_block"]["example"] == ""  # never rendered from a bad name
