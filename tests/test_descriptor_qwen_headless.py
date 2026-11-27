"""P-agent-parity.descriptor-data.qwen: Qwen Code is a launchable lane worker on DOCUMENTED facts.

Docs-only (no qwen probe consent, D-any-to-any-answers-2026-11-26): every [headless], [autonomy] and
[detect] fact is `documented` with its source and date, never `verified`. The MCP door is the one the
docs give: QWEN_HOME moves the global config directory, whose settings.json holds mcpServers. Nothing
is installed or run here: the fake `qwen` records its argv, environment, stdin and the lane home's
settings.json.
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

# ruff: noqa: F811

QWEN = HR.get("qwen")

FAKE = """#!{py}
import json, os, sys
a = sys.argv[1:]
home = os.environ.get("QWEN_HOME", "")
cfg = os.path.join(home, "settings.json")
json.dump({{"argv": a, "qwen_home": home, "home": os.environ.get("HOME"), "cwd": os.getcwd(),
           "stdin": sys.stdin.read(),
           "config": open(cfg).read() if os.path.exists(cfg) else None}}, open({rec!r}, "w"))
print(json.dumps({{"type": "system", "subtype": "session_start", "session_id": "s-1"}}), flush=True)
print(json.dumps({{"type": "result", "subtype": "success", "session_id": "s-1"}}), flush=True)
"""


def fake_qwen(tmp_path) -> OC.Binary:
    d = tmp_path / "qbin"
    d.mkdir(exist_ok=True)
    p = d / "qwen"
    p.write_text(FAKE.format(py=sys.executable, rec=str(tmp_path / "qrecord.json")))
    p.chmod(0o755)
    return OC.Binary("qwen", str(p), "docs", True)


def test_the_shipped_qwen_descriptor_is_launchable():
    assert PR.why_not("qwen") == ""


def test_qwen_headless_takes_the_task_on_stdin_and_streams_json():
    hl = QWEN.headless
    assert hl.argv == ("qwen",)
    assert hl.model_flag == "--model" and hl.resume_flag == "--resume"
    assert (hl.output_flag, hl.output_format) == ("--output-format", "stream-json")
    assert hl.max_turns_flag == "--max-session-turns"
    assert hl.mcp_flag == ""
    assert QWEN.autonomy.profiles == {"yolo": "--approval-mode yolo"}
    assert {"0", "53", "55", "130"} <= set(hl.exit_codes)


def test_qwen_mcp_door_is_settings_json_in_a_lane_private_qwen_home():
    m = QWEN.mcp
    assert (m.config_file, m.config_format, m.config_key, m.home_env) == (
        "settings.json",
        "json",
        "mcpServers",
        "QWEN_HOME",
    )
    assert m.config_settings == {"security.auth.selectedType": "openai"}
    entry = {"command": "ddflow", "args": ["mcp"], "env": {"DDFLOW_AGENT": "lane-1"}}
    assert json.loads(HC.render("json", HC.document(m, entry))) == {
        "mcpServers": {"ddflow": entry},
        "security": {"auth": {"selectedType": "openai"}},
    }
    assert "DOCUMENTED, not run" in m.note


def test_the_launch_spec_with_a_turn_cap_and_a_resume():
    spec = LD.spec_from_headless(
        "q", QWEN.headless, autonomy=QWEN.autonomy, model="m", session="s", max_turns=30
    )
    assert spec.argv == (
        "qwen", "--model", "{model}", "--max-session-turns", "{max_turns}", "--resume",
        "{session}", "--approval-mode", "yolo", "--output-format", "stream-json",
    )  # fmt: skip


def test_every_headless_autonomy_and_detect_fact_is_documented_and_dated():
    sections = ("headless", "autonomy", "detect")
    given = [
        f"{sec}.{f.name}"
        for sec in sections
        for f in dataclasses.fields(getattr(QWEN, sec))
        if f.name != "none" and getattr(getattr(QWEN, sec), f.name)
    ]
    values = sorted({*given, *(k for k in QWEN.facts if k.split(".")[0] in sections)})
    assert "headless.effort_flag" in values
    for k in values:
        fact = QWEN.facts.get(k)
        assert fact is not None, f"{k} has a value but no [facts] entry"
        # a value the lane uses is documented; only a documented ABSENCE (an empty field) may be
        # unverified; nothing is verified, since nothing was run
        want = {"documented"} if k in given else {"documented", "unverified"}
        assert fact["s"] in want, k
        assert fact["d"] == "2026-11-27" and fact["src"], k


def test_a_qwen_lane_gets_the_argv_a_private_home_and_the_task_on_stdin(
    tmp_path, tree, monkeypatch
):
    real = tmp_path / "real-home"
    real.mkdir()
    monkeypatch.setenv("HOME", str(real))
    repo, wt, home = tree
    r = LN.launch(
        request(tmp_path, tree, t=tpl(harness="qwen", name="qw"), binary=fake_qwen(tmp_path))
    )
    assert isinstance(r, LN.Launched), r
    list(r.driver.events(r.handle, idle_s=10))
    seen = json.loads((tmp_path / "qrecord.json").read_text())
    a = seen["argv"]
    assert a[a.index("--model") + 1] == "SERVED-MODEL-ID"
    assert a[a.index("--approval-mode") + 1] == "yolo"
    assert seen["qwen_home"].startswith(str(home)) and seen["home"] == str(home)
    cfg = json.loads(seen["config"])
    assert list(cfg["mcpServers"]) == ["ddflow"]
    assert cfg["mcpServers"]["ddflow"]["env"]["DDFLOW_AGENT"] == "lane-7"
    assert seen["cwd"] == str(wt)
    assert "lane-7" in seen["stdin"]
    assert list(real.iterdir()) == []
    r.driver.stop(r.handle)
    r.release()
    PR.resolve("qwen", repo).cleanup(home)
    assert not (home / PR.PRIVATE_DIR).exists()
