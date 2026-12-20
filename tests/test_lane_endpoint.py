"""SW-local-endpoint: a route as data rendered into a lane-private provider block."""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path

import pytest

from ddflow.infra import paths
from ddflow.services import modelreg
from ddflow.services.lane_driver import Result
from ddflow.services.lanes import endpoint as E

EXAMPLE = paths.package_dir() / "models" / "routes" / "local.example.toml"


def _cat(tmp_path: Path, text: str | None = None) -> modelreg.Catalog:
    (tmp_path / "models.toml").write_text(text if text is not None else EXAMPLE.read_text())
    return modelreg.load(local_dir=tmp_path)


def test_shipped_data_is_well_formed(tmp_path):
    assert E.data_problems() == []
    assert modelreg.validate(_cat(tmp_path)) == []


def test_resolve_example_route(tmp_path):
    ep = E.resolve(_cat(tmp_path), "lan-vllm")
    assert isinstance(ep, Result) and not ep.ok  # tool_call is only unverified: refused
    assert "tool calls are not verified" in ep.detail
    ep = E.resolve(_cat(tmp_path), "lan-vllm", require_tools=False)
    assert isinstance(ep, E.Endpoint)
    assert (ep.model, ep.window, ep.concurrency, ep.free) == ("SERVED-MODEL-ID", None, None, True)


def _verified(tmp_path):
    t = EXAMPLE.read_text().replace('s = "unverified"', 's = "verified"')
    return _cat(tmp_path, t)


def test_verified_route_renders_for_both_harnesses(tmp_path):
    ep = E.resolve(_verified(tmp_path), "lan-vllm")
    assert isinstance(ep, E.Endpoint) and ep.tool_call and ep.window == 32768
    assert ep.concurrency == 2 and ep.streaming is True
    for harness in ("kilo", "opencode"):
        home = tmp_path / harness
        p = E.write_private(ep, harness, home)
        assert isinstance(p, Path) and p.is_relative_to(home)
        assert stat.S_IMODE(p.stat().st_mode) == 0o600
        doc = json.loads(p.read_text())
        prov = doc["provider"][ep.provider]
        assert prov["options"]["baseURL"] == ep.base_url
        assert prov["options"]["apiKey"] == "{env:LAN_ENDPOINT_KEY}"
        m = prov["models"]["SERVED-MODEL-ID"]
        assert m["tool_call"] is True and m["limit"] == {"context": 32768, "output": 4096}
        assert doc["model"] == E.model_arg(ep)


def test_key_by_name_only_and_keyless(tmp_path, monkeypatch):
    monkeypatch.delenv("LAN_ENDPOINT_KEY", raising=False)
    t = EXAMPLE.read_text().replace(', api_key_env = "LAN_ENDPOINT_KEY"', "")
    ep = E.resolve(_cat(tmp_path, t.replace('s = "unverified"', 's = "verified"')), "lan-vllm")
    assert isinstance(ep, E.Endpoint) and E.launch_env(ep) == {}
    assert "apiKey" not in json.loads(E.render(ep, "kilo"))["provider"][ep.provider]["options"]
    ep2 = E.resolve(_verified(tmp_path), "lan-vllm")
    assert E.launch_env(ep2) == {"LAN_ENDPOINT_KEY": "LAN_ENDPOINT_KEY"}
    assert "key_env='LAN_ENDPOINT_KEY'" in repr(ep2)
    monkeypatch.setenv("LAN_ENDPOINT_KEY", "sk-sentinel-value")
    pr = E.prepare(_verified(tmp_path), "lan-vllm", "kilo", tmp_path / "hh")
    assert pr.env == {"LAN_ENDPOINT_KEY": "LAN_ENDPOINT_KEY"}
    assert pr.secret_env == {}
    assert "sk-sentinel-value" not in repr(pr) + pr.config.read_text()
    assert "ENDPOINT-HOST" not in repr(ep2)


def test_launch_env_resolves_a_key_file_when_the_variable_is_unset(tmp_path, monkeypatch):
    # A keyed lane endpoint whose key lives ONLY in its key file must still launch: the
    # resolver reads the variable first, then the file, `secret_env` hands the file's value
    # to the child under the variable name -- and `launch_env` asks for nothing live (a
    # missing source name would wrongly refuse a file key whose variable is not set).
    keyfile = tmp_path / "endpoint.key"
    keyfile.write_text("sk-key-from-file")
    keyfile.chmod(0o600)
    t = EXAMPLE.read_text().replace('s = "unverified"', 's = "verified"')
    t = t.replace(
        'api_key_env = "LAN_ENDPOINT_KEY"',
        f'api_key_env = "LAN_ENDPOINT_KEY", api_key_file = "{keyfile}"',
    )
    monkeypatch.delenv("LAN_ENDPOINT_KEY", raising=False)
    ep = E.resolve(_cat(tmp_path, t), "lan-vllm")
    assert isinstance(ep, E.Endpoint)
    assert E.resolve_key(ep).value == "sk-key-from-file"
    assert E.launch_env(ep) == {}
    assert E.secret_env(ep) == {"LAN_ENDPOINT_KEY": "sk-key-from-file"}
    assert "LAN_ENDPOINT_KEY" not in os.environ


def test_prepare_of_a_file_key_with_the_variable_unset_writes_a_prepared(tmp_path, monkeypatch):
    # The prepare-level shape the helper-level contract pins: a keyed lane endpoint whose key
    # lives ONLY in its key file still write a Prepared -- env names nothing live (so the
    # launcher never refuses a file key whose variable is unset) and the file value travels
    # in secret_env alone.
    keyfile = tmp_path / "endpoint.key"
    keyfile.write_text("sk-key-from-file")
    keyfile.chmod(0o600)
    t = EXAMPLE.read_text().replace('s = "unverified"', 's = "verified"')
    t = t.replace(
        'api_key_env = "LAN_ENDPOINT_KEY"',
        f'api_key_env = "LAN_ENDPOINT_KEY", api_key_file = "{keyfile}"',
    )
    monkeypatch.delenv("LAN_ENDPOINT_KEY", raising=False)
    pr = E.prepare(_cat(tmp_path, t), "lan-vllm", "kilo", tmp_path / "home")
    assert isinstance(pr, E.Prepared)
    assert pr.env == {} and pr.secret_env == {"LAN_ENDPOINT_KEY": "sk-key-from-file"}


@pytest.mark.parametrize(
    "old,new,msg",
    [
        ('api_key_env = "LAN_ENDPOINT_KEY"', 'api_key_env = "sk-abc def"', "NAME"),
        ("http://ENDPOINT-HOST", "http://user:pw@ENDPOINT-HOST", "credentials"),
        ('kind = "openai"', 'kind = "anthropic"', "OpenAI-compatible"),
        (', model = "SERVED-MODEL-ID"', "", "no served model"),
    ],
)
def test_bad_routes_are_unavailable(tmp_path, old, new, msg):
    r = E.resolve(_cat(tmp_path, EXAMPLE.read_text().replace(old, new)), "lan-vllm")
    assert isinstance(r, Result) and msg in r.detail


def test_unknown_route_and_harness(tmp_path):
    cat = _verified(tmp_path)
    assert "no route" in E.resolve(cat, "nope").detail
    ep = E.resolve(cat, "lan-vllm")
    assert isinstance(E.render(ep, "claude"), Result)
    assert E.layout("kilo")["custom_provider"]["s"] == "verified"
    assert E.layout("opencode")["custom_provider"]["s"] == "verified"


def test_probe_is_unavailable_not_passed(tmp_path):
    ep = E.resolve(_verified(tmp_path), "lan-vllm")
    r = E.probe_plan(ep, "kilo")
    assert r.status == "unavailable" and "operator" in r.detail


def test_template_ships_and_example_has_no_real_address():
    text = EXAMPLE.read_text()
    assert "ENDPOINT-HOST" in text and "192.168" not in text and "sk-" not in text


def test_prepare_writes_private_block_and_reports_probe(tmp_path, monkeypatch):
    monkeypatch.setenv("LAN_ENDPOINT_KEY", "sk-sentinel-value")
    pr = E.prepare(_verified(tmp_path), "lan-vllm", "kilo", tmp_path / "home")
    assert isinstance(pr, E.Prepared) and pr.config.is_file()
    assert (
        pr.env == {"LAN_ENDPOINT_KEY": "LAN_ENDPOINT_KEY"}
        and pr.model.endswith("/SERVED-MODEL-ID")
        and pr.secret_env == {}
    )
    assert pr.probe.status == "unavailable"
    assert E.prepare(_cat(tmp_path), "lan-vllm", "kilo", tmp_path / "h2").status == "unavailable"
    assert not (tmp_path / "h2").exists()  # a refused route writes nothing


def test_keyed_endpoint_with_no_key_refuses_at_prepare(tmp_path, monkeypatch):
    monkeypatch.delenv("LAN_ENDPOINT_KEY", raising=False)
    r = E.prepare(_verified(tmp_path), "lan-vllm", "kilo", tmp_path / "home")
    assert isinstance(r, Result) and "LAN_ENDPOINT_KEY" in r.detail
    assert not (tmp_path / "home").exists()  # a keyed route with no key writes nothing


def test_limit_needs_both_numbers(tmp_path):
    t = EXAMPLE.read_text().replace('s = "unverified"', 's = "verified"')
    t = "\n".join(ln for ln in t.splitlines() if not ln.startswith("max_output"))
    ep = E.resolve(_cat(tmp_path, t), "lan-vllm")
    assert ep.window == 32768 and ep.max_output is None
    m = json.loads(E.render(ep, "kilo"))["provider"][ep.provider]["models"]["SERVED-MODEL-ID"]
    assert "limit" not in m  # kilo skips a model with context but no output


def test_malformed_route_row_is_unavailable_and_old_file_mode_is_tightened(tmp_path):
    bad = '[route.x]\nclass = "local"\nendpoint = "http://h/v1"\n'
    r = E.resolve(_cat(tmp_path, bad), "x")
    assert isinstance(r, Result) and "not an OpenAI" in r.detail
    ep = E.resolve(_verified(tmp_path), "lan-vllm")
    old = tmp_path / "h" / ".config" / "kilo" / "kilo.json"
    old.parent.mkdir(parents=True)
    old.write_text("{}")
    old.chmod(0o644)
    E.write_private(ep, "kilo", tmp_path / "h")
    assert stat.S_IMODE(old.stat().st_mode) == 0o600


def _url_cat(tmp_path, url):
    t = EXAMPLE.read_text().replace("http://ENDPOINT-HOST:8000/v1", url)
    return _cat(tmp_path, t)


@pytest.mark.parametrize("url", ["https://h/v1?api_key=sk-1", "https://h/v1#x"])
def test_url_with_query_or_fragment_is_refused(tmp_path, url):
    r = E.resolve(_url_cat(tmp_path, url), "lan-vllm", require_tools=False)
    assert isinstance(r, Result) and "query" in r.detail


@pytest.mark.parametrize("url", ["https://h", "http://h:8000/v1/", "https://h/compatible-mode/v1"])
def test_plain_and_multi_segment_urls_are_accepted(tmp_path, url):
    r = E.resolve(_url_cat(tmp_path, url), "lan-vllm", require_tools=False)
    assert isinstance(r, E.Endpoint) and r.base_url == url


def test_env_name_with_newline_is_refused(tmp_path):
    t = EXAMPLE.read_text().replace('"LAN_ENDPOINT_KEY"', '"LAN_ENDPOINT_KEY\\n"')
    r = E.resolve(_cat(tmp_path, t), "lan-vllm", require_tools=False)
    assert isinstance(r, Result) and "NAME" in r.detail


def test_unverified_harness_is_refused_unless_allowed(tmp_path, monkeypatch):
    real = E.layout

    def unread(h):
        lay = dict(real(h))
        lay["custom_provider"] = {"v": True, "s": "unverified"}
        return lay

    monkeypatch.setattr(E, "layout", unread)
    monkeypatch.setenv("LAN_ENDPOINT_KEY", "sk-sentinel-value")  # the key is not what is tested
    cat = _verified(tmp_path)
    r = E.prepare(cat, "lan-vllm", "opencode", tmp_path / "o")
    assert isinstance(r, Result) and "unverified" in r.detail and not (tmp_path / "o").exists()
    assert isinstance(
        E.prepare(cat, "lan-vllm", "opencode", tmp_path / "o", allow_unverified_harness=True),
        E.Prepared,
    )


def test_non_string_endpoint_values_are_refused(tmp_path):
    t = EXAMPLE.read_text().replace('api_key_env = "LAN_ENDPOINT_KEY"', "api_key_env = true")
    r = E.resolve(_cat(tmp_path, t), "lan-vllm", require_tools=False)
    assert isinstance(r, Result) and "strings" in r.detail


def test_harness_recorded_as_not_accepting_is_refused(tmp_path, monkeypatch):
    real = E.layout("kilo")
    bad = {**real, "custom_provider": {**real["custom_provider"], "v": False}}
    monkeypatch.setattr(E, "layout", lambda h: bad)
    r = E.prepare(_verified(tmp_path), "lan-vllm", "kilo", tmp_path / "x")
    assert isinstance(r, Result) and "NOT accepting" in r.detail


def test_a_rows_settings_are_rendered_and_a_row_without_them_adds_nothing(tmp_path, monkeypatch):
    # OC-lane-launch-parity: the extra top-level keys are the row's data, not template text
    ep = E.resolve(_verified(tmp_path), "lan-vllm")
    real = E.layout("kilo")
    assert json.loads(E.render(ep, "kilo"))["share"] == real["settings"]["share"]
    bare = {k: v for k, v in real.items() if k not in ("settings", "only_provider_key")}
    monkeypatch.setattr(E, "layout", lambda h: bare)
    assert set(json.loads(E.render(ep, "kilo"))) == {"$schema", "provider", "model"}
    more = {**bare, "settings": {"share": "manual", "snapshot": False}}
    monkeypatch.setattr(E, "layout", lambda h: more)
    doc = json.loads(E.render(ep, "kilo"))
    assert (doc["share"], doc["snapshot"]) == ("manual", False)


@pytest.mark.parametrize("bad", [{"model": "x/y"}, {"provider": {}}, {"mcp": {}}, "share"])
def test_settings_may_not_replace_what_the_block_writes_itself(bad):
    assert E._settings_problems("h", {"settings": bad})
    assert E._settings_problems("h", {"settings": {"share": "disabled"}}) == []
    assert E._settings_problems("h", {}) == []


@pytest.mark.parametrize("harness", ["kilo", "opencode"])
def test_a_lane_config_enables_only_its_own_provider(tmp_path, harness):
    """Bd4973218d6: opencode lists its hosted `opencode` provider (kilo its gateway) in a lane
    with no key; the lane's private config must name its own provider as the only one."""
    ep = E.resolve(_verified(tmp_path), "lan-vllm")
    doc = json.loads(E.render(ep, harness))
    assert doc["enabled_providers"] == [ep.provider]
    assert list(doc["provider"]) == [ep.provider]


def test_a_row_without_the_only_provider_key_adds_none(tmp_path, monkeypatch):
    ep = E.resolve(_verified(tmp_path), "lan-vllm")
    bare = {k: v for k, v in E.layout("kilo").items() if k != "only_provider_key"}
    monkeypatch.setattr(E, "layout", lambda h: bare)
    assert "enabled_providers" not in json.loads(E.render(ep, "kilo"))
