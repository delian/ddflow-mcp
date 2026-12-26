"""P-agent-parity.descriptor-data.codex: the Codex CLI descriptor is a launchable lane worker.

The facts come from the vendor docs and a container probe of codex-cli 0.172.0 (2026-11-26,
probes/agents/codex: --help, `codex mcp list` on a lane home, and `codex exec` against a canned
local stub endpoint; no model was called). Here nothing is installed and nothing real runs: the
fake `codex` records its argv, environment, stdin and the lane home's config.toml, and prints the
JSONL events the probe recorded.
"""

from __future__ import annotations

import dataclasses
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_lane_launch_generic import _env, request, tpl, tree  # noqa: F401

from ddflow.adapters import toml as TOML
from ddflow.services import harnessreg as HR
from ddflow.services import lane_driver as LD
from ddflow.services.lanes import home_config as HC
from ddflow.services.lanes import launch as LN
from ddflow.services.lanes import opencode as OC
from ddflow.services.lanes import prepare as PR
from ddflow.services.spawn import facts as SF

# ruff: noqa: F811

CODEX = HR.get("codex")
FACT_STATES = {"verified", "documented", "unverified", "none"}

FAKE = """#!{py}
import json, os, sys
a = sys.argv[1:]
home = os.environ.get("CODEX_HOME", "")
cfg = os.path.join(home, "config.toml")
json.dump({{"argv": a, "codex_home": home, "home": os.environ.get("HOME"), "cwd": os.getcwd(),
           "stdin": sys.stdin.read(),
           "config": open(cfg).read() if os.path.exists(cfg) else None}}, open({rec!r}, "w"))
print(json.dumps({{"type": "thread.started", "thread_id": "t-1"}}), flush=True)
print(json.dumps({{"type": "turn.started"}}), flush=True)
print(json.dumps({{"type": "item.completed", "item": {{"id": "i1", "type": "agent_message", "text": "ok"}}}}), flush=True)
print(json.dumps({{"type": "turn.completed", "usage": {{"input_tokens": 11, "cached_input_tokens": 0, "output_tokens": 2, "reasoning_output_tokens": 0}}}}), flush=True)
"""


def fake_codex(tmp_path) -> OC.Binary:
    d = tmp_path / "cbin"
    d.mkdir(exist_ok=True)
    p = d / "codex"
    p.write_text(FAKE.format(py=sys.executable, rec=str(tmp_path / "crecord.json")))
    p.chmod(0o755)
    return OC.Binary("codex", str(p), "0.172.0", True)


def test_the_shipped_codex_descriptor_is_launchable():
    assert PR.why_not("codex") == ""


def test_codex_headless_is_codex_exec_with_jsonl_and_a_sandboxed_default():
    hl = CODEX.headless
    assert hl.argv == ("codex", "exec")  # no prompt word: the prompt arrives on stdin
    assert hl.model_flag == "--model"
    assert (hl.output_flag, hl.output_format) == ("--json", "")  # --json takes no value
    assert hl.resume_flag == ""  # resume is a subcommand (codex exec resume <id>), not a flag
    assert hl.mcp_flag == ""  # the door is the lane home's config.toml
    assert CODEX.autonomy.profiles[hl.autonomy] == "--sandbox workspace-write"
    assert "danger" not in " ".join(CODEX.autonomy.profiles.values())  # never offered by default
    assert set(CODEX.autonomy.profiles) == {"workspace-write"}  # the one profile a probe launched
    assert hl.exit_codes["0"] and hl.exit_codes["2"]


def test_codex_mcp_door_is_config_toml_in_a_lane_private_codex_home():
    m = CODEX.mcp
    assert (m.config_file, m.config_format, m.config_key, m.home_env) == (
        "config.toml",
        "toml",
        "mcp_servers",
        "CODEX_HOME",
    )
    entry = {"command": "ddflow", "args": ["mcp"], "env": {"DDFLOW_AGENT": "lane-1"}}
    text = HC.render("toml", HC.document(m, entry))
    doc = TOML.DEFAULT.loads(text)
    # the exact table codex 0.172.0 listed as enabled (probes/agents/codex/out/p12-mcp-get.stdout)
    assert doc["mcp_servers"] == {"ddflow": entry}  # beside it: tests/test_codex_lane_quiet.py
    assert "2026-11-26" in m.note and "verified" in m.note  # [mcp] takes no [facts] overlay


def test_codex_is_detected_by_its_binary_and_its_mcp_client_name():
    assert CODEX.detect.process_names == ("codex",)
    assert CODEX.detect.client_names == ("codex-mcp-client",)


def test_the_launch_spec_puts_model_autonomy_and_json_after_exec():
    spec = LD.spec_from_headless(
        "codex", CODEX.headless, autonomy=CODEX.autonomy, model="gpt-x", cwd="/w"
    )
    assert spec.argv == (
        "codex", "exec", "--model", "{model}", "--sandbox", "workspace-write", "--json",
    )  # fmt: skip
    asked = LD.spec_from_headless("codex", CODEX.headless, autonomy=CODEX.autonomy, session="t-1")
    assert isinstance(asked, LD.Result) and asked.status == "unavailable"  # never a guessed flag


def test_spawn_facts_plan_codex_exec_with_the_brief_and_a_cwd_flag():
    f = SF.load("codex")
    assert f.where == "descriptor"
    assert f.argv == ("{binary}", "exec", "{brief}", "--json")
    assert f.cwd_flag == "-C"
    assert f.permissions["workspace-write"] == ("--sandbox", "workspace-write")
    assert any("budget" in u for u in f.unverified)  # no cost cap flag: said, not guessed


def test_every_headless_autonomy_and_detect_value_has_a_dated_fact():
    # derived from the descriptor's own values, so a new key without a fact fails here; a fact on
    # an empty field (resume_flag, output_format: a documented absence) is checked as well.
    # The [mcp] door takes no [facts] overlay (Bc41e66c025): its date is pinned in the note test
    sections = ("headless", "autonomy", "detect")
    given = [
        f"{sec}.{f.name}"
        for sec in sections
        for f in dataclasses.fields(getattr(CODEX, sec))
        if f.name != "none" and getattr(getattr(CODEX, sec), f.name)
    ]
    # plus every fact the three sections carry, empty values included (a documented absence)
    values = sorted({*given, *(k for k in CODEX.facts if k.split(".")[0] in sections)})
    assert (
        len(given) == 9
    )  # argv, model_flag, output_flag, autonomy, exit_codes, key_env, profiles, 2 detect
    assert {"headless.resume_flag", "headless.output_format"} <= set(values)
    for k in values:
        fact = CODEX.facts.get(k)
        assert fact is not None, f"{k} has a value but no [facts] entry"
        assert fact["s"] in FACT_STATES, k
        assert fact["d"] in ("2026-11-26", "2026-11-27") and fact["src"], k
        if fact["s"] == "verified":
            assert fact.get("ver") == "0.172.0", k


def test_a_codex_lane_gets_the_argv_a_private_codex_home_and_the_task_on_stdin(
    tmp_path, tree, monkeypatch
):
    real = tmp_path / "real-home"
    real.mkdir()
    monkeypatch.setenv("HOME", str(real))
    repo, wt, home = tree
    t = tpl(harness="codex", name="cx")
    r = LN.launch(request(tmp_path, tree, t=t, binary=fake_codex(tmp_path)))
    assert isinstance(r, LN.Launched), r
    list(r.driver.events(r.handle, idle_s=10))
    seen = json.loads((tmp_path / "crecord.json").read_text())
    a = seen["argv"]
    assert a[0] == "exec"
    assert a[a.index("--model") + 1] == "SERVED-MODEL-ID"
    assert a[a.index("--sandbox") + 1] == "workspace-write" and "--json" in a
    assert seen["codex_home"].startswith(str(home)) and seen["home"] == str(home)
    cfg = TOML.DEFAULT.loads(seen["config"])
    assert list(cfg["mcp_servers"]) == ["ddflow"]
    assert cfg["mcp_servers"]["ddflow"]["env"]["DDFLOW_AGENT"] == "lane-7"
    assert seen["cwd"] == str(wt)
    assert "lane-7" in seen["stdin"]  # the task and identity arrive on stdin
    assert list(real.iterdir()) == []
    r.driver.stop(r.handle)
    r.release()
    PR.resolve("codex", repo).cleanup(home)
    assert not (home / PR.PRIVATE_DIR).exists()
