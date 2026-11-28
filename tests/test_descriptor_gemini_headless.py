"""P-agent-parity.descriptor-data.gemini: the Gemini CLI descriptor is a launchable lane worker.

Facts come from the vendor docs and a container probe of @google/gemini-cli 0.71.1 (2026-11-26,
probes/agents/gemini: --help, `gemini mcp list` on a lane home, headless runs against a canned
local Gemini-API stub; no model was called). Nothing is installed or run here: the fake `gemini`
records its argv, environment, stdin and the lane home's settings.json, and prints the
stream-json events the probe recorded.
"""

from __future__ import annotations

import dataclasses
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_lane_launch_generic import _env, request, tpl, tree  # noqa: F401

from ddflow.services import harnessreg as HR
from ddflow.services import lane_driver as LD
from ddflow.services.lanes import home_config as HC
from ddflow.services.lanes import launch as LN
from ddflow.services.lanes import opencode as OC
from ddflow.services.lanes import prepare as PR
from ddflow.services.spawn import facts as SF

# ruff: noqa: F811

GEMINI = HR.get("gemini")
FACT_STATES = {"verified", "documented", "unverified", "none"}

FAKE = """#!{py}
import json, os, sys
a = sys.argv[1:]
home = os.environ.get("GEMINI_CLI_HOME", "")
cfg = os.path.join(home, ".gemini", "settings.json")
json.dump({{"argv": a, "gemini_home": home, "home": os.environ.get("HOME"), "cwd": os.getcwd(),
           "stdin": sys.stdin.read(),
           "config": open(cfg).read() if os.path.exists(cfg) else None}}, open({rec!r}, "w"))
print(json.dumps({{"type": "init", "session_id": "s-1", "model": "m"}}), flush=True)
print(json.dumps({{"type": "message", "role": "assistant", "content": "ok", "delta": True}}), flush=True)
print(json.dumps({{"type": "result", "status": "success", "stats": {{"total_tokens": 13, "input_tokens": 11, "output_tokens": 2}}}}), flush=True)
"""


def fake_gemini(tmp_path) -> OC.Binary:
    d = tmp_path / "gbin"
    d.mkdir(exist_ok=True)
    p = d / "gemini"
    p.write_text(FAKE.format(py=sys.executable, rec=str(tmp_path / "grecord.json")))
    p.chmod(0o755)
    return OC.Binary("gemini", str(p), "0.71.1", True)


def test_the_shipped_gemini_descriptor_is_launchable():
    assert PR.why_not("gemini") == ""


def test_gemini_headless_trusts_the_lane_folder_and_streams_json():
    hl = GEMINI.headless
    assert hl.argv == ("gemini",)  # no -p: a non-TTY stdin is the headless prompt
    assert hl.lane_argv == ("--skip-trust",)  # untrusted: every MCP server off, exit 55
    assert hl.model_flag == "--model"
    assert (hl.output_flag, hl.output_format) == ("--output-format", "stream-json")
    assert hl.resume_flag == "--resume"
    assert hl.mcp_flag == ""
    # auto_edit hides run_shell_command and every MCP tool from a headless model (probed)
    assert GEMINI.autonomy.profiles[hl.autonomy] == "--approval-mode yolo"
    assert set(GEMINI.autonomy.profiles) == {"yolo"}  # auto_edit hides shell and MCP tools
    assert {"0", "1", "41", "55"} <= set(hl.exit_codes)


def test_gemini_mcp_door_is_settings_json_in_a_lane_private_gemini_cli_home():
    m = GEMINI.mcp
    assert (m.config_file, m.config_format, m.config_key, m.home_env) == (
        ".gemini/settings.json",
        "json",
        "mcpServers",
        "GEMINI_CLI_HOME",
    )
    assert m.config_settings == {"security.auth.selectedType": "gemini-api-key"}
    entry = {"command": "ddflow", "args": ["mcp"], "env": {"DDFLOW_AGENT": "lane-1"}}
    doc = json.loads(HC.render("json", HC.document(m, entry)))
    assert doc == {
        "mcpServers": {"ddflow": entry},
        "security": {"auth": {"selectedType": "gemini-api-key"}},
    }
    assert "Verified 2026-11-26 on @google/gemini-cli 0.71.1" in m.note


def test_gemini_is_detected_by_its_binary_and_its_mcp_client_name():
    assert GEMINI.detect.process_names == ("gemini",)
    assert GEMINI.detect.client_names == ("gemini-cli-mcp-client",)


def test_the_launch_spec_and_a_resume():
    spec = LD.spec_from_headless(
        "gemini", GEMINI.headless, autonomy=GEMINI.autonomy, model="m", session="s-1"
    )
    assert spec.argv == (
        "gemini", "--skip-trust", "--model", "{model}", "--resume", "{session}",
        "--approval-mode", "yolo", "--output-format", "stream-json",
    )  # fmt: skip


def test_spawn_facts_plan_gemini_with_the_brief_after_p():
    f = SF.load("gemini")
    assert f.where == "descriptor"
    assert f.argv[:1] == ("{binary}",) and "{brief}" in f.argv
    assert f.permissions == {"yolo": ("--approval-mode", "yolo")}


def test_every_headless_autonomy_and_detect_value_has_a_dated_fact():
    # derived from the descriptor's own values (a new key without a fact fails), plus every fact
    # those sections carry, empty values included; [mcp] takes no [facts] overlay (Bc41e66c025)
    sections = ("headless", "autonomy", "detect")
    given = [
        f"{sec}.{f.name}"
        for sec in sections
        for f in dataclasses.fields(getattr(GEMINI, sec))
        if f.name != "none" and getattr(getattr(GEMINI, sec), f.name)
    ]
    values = sorted({*given, *(k for k in GEMINI.facts if k.split(".")[0] in sections)})
    assert {"headless.lane_argv", "headless.effort_flag", "headless.max_turns_flag"} <= set(values)
    for k in values:
        fact = GEMINI.facts.get(k)
        assert fact is not None, f"{k} has a value but no [facts] entry"
        assert fact["s"] in FACT_STATES, k
        assert fact["d"] in ("2026-11-26", "2026-11-27") and fact["src"], k
        if fact["s"] == "verified":
            assert fact.get("ver") == "0.71.1", k


def test_a_gemini_lane_gets_the_argv_a_private_home_and_the_task_on_stdin(
    tmp_path, tree, monkeypatch
):
    real = tmp_path / "real-home"
    real.mkdir()
    monkeypatch.setenv("HOME", str(real))
    repo, wt, home = tree
    r = LN.launch(
        request(tmp_path, tree, t=tpl(harness="gemini", name="gm"), binary=fake_gemini(tmp_path))
    )
    assert isinstance(r, LN.Launched), r
    list(r.driver.events(r.handle, idle_s=10))
    seen = json.loads((tmp_path / "grecord.json").read_text())
    a = seen["argv"]
    assert a[0] == "--skip-trust"
    assert a[a.index("--model") + 1] == "SERVED-MODEL-ID"
    assert a[a.index("--approval-mode") + 1] == "yolo"
    assert a[a.index("--output-format") + 1] == "stream-json"
    assert seen["gemini_home"].startswith(str(home)) and seen["home"] == str(home)
    cfg = json.loads(seen["config"])
    assert list(cfg["mcpServers"]) == ["ddflow"]
    assert cfg["mcpServers"]["ddflow"]["env"]["DDFLOW_AGENT"] == "lane-7"
    assert seen["cwd"] == str(wt)
    assert "lane-7" in seen["stdin"]
    assert list(real.iterdir()) == []
    r.driver.stop(r.handle)
    r.release()
    PR.resolve("gemini", repo).cleanup(home)
    assert not (home / PR.PRIVATE_DIR).exists()
