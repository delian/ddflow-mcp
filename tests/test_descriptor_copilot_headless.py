"""P-agent-parity.descriptor-data.copilot: the GitHub Copilot CLI descriptor is a launchable lane worker.

Headless `copilot` first (ACP stays COP-acp-lane). Facts come from `copilot --help` and a container
probe of @github/copilot 1.0.116 (2026-11-26, probes/agents/copilot: a BYOK canned local stub with
COPILOT_OFFLINE=true, no GitHub login, no model called). Nothing is installed or run here: the fake
`copilot` records its argv, environment, stdin and the lane home's mcp-config.json, and prints the
JSONL events the probe recorded.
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

COPILOT = HR.get("copilot")
FACT_STATES = {"verified", "documented", "unverified", "none"}
SCOPED = "--allow-tool write --allow-tool shell --allow-tool ddflow --deny-tool 'shell(git push)'"

FAKE = """#!{py}
import json, os, sys
a = sys.argv[1:]
home = os.environ.get("COPILOT_HOME", "")
cfg = os.path.join(home, "mcp-config.json")
json.dump({{"argv": a, "copilot_home": home, "home": os.environ.get("HOME"), "cwd": os.getcwd(),
           "stdin": sys.stdin.read(),
           "config": open(cfg).read() if os.path.exists(cfg) else None}}, open({rec!r}, "w"))
print(json.dumps({{"type": "session.start", "data": {{"sessionId": "s-1"}}}}), flush=True)
print(json.dumps({{"type": "assistant.message", "data": {{"content": "ok"}}}}), flush=True)
print(json.dumps({{"type": "result", "sessionId": "s-1", "exitCode": 0}}), flush=True)
"""


def fake_copilot(tmp_path) -> OC.Binary:
    d = tmp_path / "cpbin"
    d.mkdir(exist_ok=True)
    p = d / "copilot"
    p.write_text(FAKE.format(py=sys.executable, rec=str(tmp_path / "cprecord.json")))
    p.chmod(0o755)
    return OC.Binary("copilot", str(p), "1.0.116", True)


def test_the_shipped_copilot_descriptor_is_launchable():
    assert PR.why_not("copilot") == ""


def test_copilot_headless_is_copilot_with_the_task_on_stdin_and_a_scoped_default():
    hl = COPILOT.headless
    assert hl.argv == ("copilot",)  # stdin prompt; -p also works (p16)
    assert hl.model_flag == "--model" and hl.effort_flag == "--reasoning-effort"
    assert (hl.output_flag, hl.output_format) == ("--output-format", "json")
    assert hl.resume_flag == "--resume"
    assert hl.mcp_flag == ""  # --additional-mcp-config needs @path; the door is the home file
    assert COPILOT.autonomy.profiles[hl.autonomy] == SCOPED  # git push denied by default
    assert "--yolo" not in " ".join(COPILOT.autonomy.profiles.values())
    assert {"0", "1"} <= set(hl.exit_codes)


def test_copilot_mcp_door_is_mcp_config_json_in_a_lane_private_copilot_home():
    m = COPILOT.mcp
    assert (m.config_file, m.config_format, m.config_key, m.home_env) == (
        "mcp-config.json",
        "json",
        "mcpServers",
        "COPILOT_HOME",
    )
    entry = {"command": "ddflow", "args": ["mcp"], "env": {"DDFLOW_AGENT": "lane-1"}}
    assert json.loads(HC.render("json", HC.document(m, entry))) == {"mcpServers": {"ddflow": entry}}
    assert "Verified 2026-11-26 on @github/copilot 1.0.116" in m.note


def test_copilot_is_detected_by_its_mcp_client_name():
    assert COPILOT.detect.client_names == ("copilot-cli",)
    assert COPILOT.facts["detect.client_names"]["s"] == "verified"


def test_the_launch_spec_with_model_effort_and_a_resume():
    spec = LD.spec_from_headless(
        "c", COPILOT.headless, autonomy=COPILOT.autonomy, model="m", effort="high", session="s-1"
    )
    a = list(spec.argv)
    assert a[:1] == ["copilot"]
    assert a[a.index("--model") + 1] == "{model}" and a[a.index("--resume") + 1] == "{session}"
    assert a[a.index("--reasoning-effort") + 1] == "{effort}"
    assert a[a.index("--deny-tool") + 1] == "shell(git push)"
    assert a[-2:] == ["--output-format", "json"]


def test_spawn_facts_plan_copilot_with_the_brief_and_a_cwd_flag():
    f = SF.load("copilot")
    assert f.where == "descriptor" and f.argv[0] == "{binary}" and "{brief}" in f.argv
    assert f.cwd_flag == "-C"
    assert any("budget" in u for u in f.unverified)


def test_every_headless_autonomy_and_detect_value_has_a_dated_fact():
    sections = ("headless", "autonomy", "detect")
    given = [
        f"{sec}.{f.name}"
        for sec in sections
        for f in dataclasses.fields(getattr(COPILOT, sec))
        if f.name != "none" and getattr(getattr(COPILOT, sec), f.name)
    ]
    values = sorted({*given, *(k for k in COPILOT.facts if k.split(".")[0] in sections)})
    for k in values:
        fact = COPILOT.facts.get(k)
        assert fact is not None, f"{k} has a value but no [facts] entry"
        assert fact["s"] in FACT_STATES, k
        assert fact["d"] in ("2026-11-26", "2026-11-27") and fact["src"], k
        if fact["s"] == "verified":
            assert fact.get("ver") == "1.0.116", k


def test_a_copilot_lane_gets_the_argv_a_private_home_and_the_task_on_stdin(
    tmp_path, tree, monkeypatch
):
    real = tmp_path / "real-home"
    real.mkdir()
    monkeypatch.setenv("HOME", str(real))
    repo, wt, home = tree
    t = tpl(harness="copilot", name="cp")
    r = LN.launch(request(tmp_path, tree, t=t, binary=fake_copilot(tmp_path)))
    assert isinstance(r, LN.Launched), r
    list(r.driver.events(r.handle, idle_s=10))
    seen = json.loads((tmp_path / "cprecord.json").read_text())
    a = seen["argv"]
    assert a[a.index("--model") + 1] == "SERVED-MODEL-ID"
    assert a[a.index("--output-format") + 1] == "json" and "--allow-tool" in a
    assert seen["copilot_home"].startswith(str(home)) and seen["home"] == str(home)
    cfg = json.loads(seen["config"])
    assert list(cfg["mcpServers"]) == ["ddflow"]
    assert cfg["mcpServers"]["ddflow"]["env"]["DDFLOW_AGENT"] == "lane-7"
    assert seen["cwd"] == str(wt)
    assert "lane-7" in seen["stdin"]
    assert list(real.iterdir()) == []
    r.driver.stop(r.handle)
    r.release()
    PR.resolve("copilot", repo).cleanup(home)
    assert not (home / PR.PRIVATE_DIR).exists()
