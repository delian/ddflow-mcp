"""HR-lane-driver: Hermes as a worker lane through the generic path, with a FAKE `hermes` binary.

Nothing is installed and nothing real runs: the fake is a script that records its argv and environment,
reads the query file, and prints the stream-json lines the 2026-11-24/25 probes verified (system/init,
tool_use, result). What is pinned is what ddflow hands Hermes: the argv (route flags, model, a turn cap
always, reasoning effort, toolsets without kanban), the lane-private HERMES_HOME holding the one ddflow
MCP entry, the queue-to-file prompt, the events, exit 75 as transient, and a silent lane stopped."""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_lane_launch_generic import _env, request, streams, tpl, tree  # noqa: F401

from ddflow.services import harnessreg as HR
from ddflow.services.lanes import launch as LN
from ddflow.services.lanes import opencode as OC
from ddflow.services.lanes import prepare as PR

# ruff: noqa: F811

FAKE = """#!{py}
import json, os, sys, time
if "--version" in sys.argv:
    print("Hermes Agent v0.23.3"); sys.exit(0)
a = sys.argv[1:]
q = a[a.index("--query-file") + 1] if "--query-file" in a else ""
home = os.environ.get("HERMES_HOME", "")
cfg = os.path.join(home, "config.yaml")
json.dump({{"argv": a, "hermes_home": home, "home": os.environ.get("HOME"), "cwd": os.getcwd(),
           "query": open(q).read() if q and os.path.exists(q) else None,
           "config": open(cfg).read() if os.path.exists(cfg) else None}}, open({rec!r}, "w"))
mode = {mode!r}
print(json.dumps({{"type": "system", "subtype": "init", "model": "m", "session_id": ""}}), flush=True)
if mode == "hang":
    time.sleep(300)
print(json.dumps({{"type": "tool_use", "name": "mcp__ddflow__ddflow_brief", "tool_call_id": "c1", "input": {{}}}}), flush=True)
print(json.dumps({{"type": "result", "session_id": "s-1", "exit_code": 0, "text": "done",
                  "tokens": {{"input": 5, "output": 2, "total": 7}}}}), flush=True)
sys.exit({code})
"""


def fake_hermes(tmp_path, *, mode="ok", code=0) -> OC.Binary:
    d = tmp_path / "hbin"
    d.mkdir(exist_ok=True)
    p = d / "hermes"
    p.write_text(
        FAKE.format(py=sys.executable, rec=str(tmp_path / "hrecord.json"), mode=mode, code=code)
    )
    p.chmod(0o755)
    return OC.Binary("hermes", str(p), "0.23.3", True)


def _launch(tmp_path, tree, *, max_turns=0, **kw):
    t = tpl(harness="hermes", effort="high", max_turns=max_turns)
    return LN.launch(request(tmp_path, tree, t=t, binary=fake_hermes(tmp_path, **kw)))


def test_the_shipped_hermes_descriptor_is_launchable_and_carries_the_lane_facts():
    assert PR.why_not("hermes") == ""
    hl = HR.get("hermes").headless
    assert hl.base_url_flag == "--base-url" and hl.effort_flag == "--reasoning"
    assert (
        hl.max_turns_default > 0
    )  # a lane ALWAYS gets a cap: agent.max_turns is unlimited by default
    assert "--provider" not in hl.argv and "-t" not in hl.argv  # the plain command stays plain
    toolsets = hl.lane_argv[hl.lane_argv.index("-t") + 1].split(",")
    assert "kanban" not in toolsets and "ddflow" in toolsets  # the MCP server's own toolset is on


def test_a_hermes_lane_is_handed_the_verified_argv(tmp_path, tree):
    r = _launch(tmp_path, tree)
    assert isinstance(r, LN.Launched), r
    list(r.driver.events(r.handle, idle_s=10))
    seen = json.loads((tmp_path / "hrecord.json").read_text())
    a = seen["argv"]
    assert a[:4] == ["chat", "--oneshot", "-Q", "--query-file"]
    assert a[a.index("--provider") + 1] == "custom"
    assert a[a.index("--base-url") + 1].startswith("http")  # the route's endpoint, not a literal
    assert a[a.index("-m") + 1] == "SERVED-MODEL-ID"
    assert a[a.index("--max-turns") + 1] == str(HR.get("hermes").headless.max_turns_default)
    assert a[a.index("--reasoning") + 1] == "high"
    assert a[a.index("--format") + 1] == "stream-json"
    assert "kanban" not in a[a.index("-t") + 1]
    r.driver.stop(r.handle)
    r.release()
    PR.resolve("hermes", tree[0]).cleanup(tree[2])


def test_the_template_turn_cap_replaces_the_default_and_never_zero(tmp_path, tree):
    r = _launch(tmp_path, tree, max_turns=7)
    assert isinstance(r, LN.Launched), r
    list(r.driver.events(r.handle, idle_s=10))
    a = json.loads((tmp_path / "hrecord.json").read_text())["argv"]
    assert a[a.index("--max-turns") + 1] == "7"
    r.driver.stop(r.handle)
    r.release()
    PR.resolve("hermes", tree[0]).cleanup(tree[2])


def test_the_lane_has_a_private_hermes_home_with_only_ddflows_mcp_entry_and_the_task_in_a_file(
    tmp_path, tree, monkeypatch
):
    real = tmp_path / "real-home"
    real.mkdir()
    monkeypatch.setenv("HOME", str(real))
    repo, wt, home = tree
    r = _launch(tmp_path, tree)
    assert isinstance(r, LN.Launched), r
    list(r.driver.events(r.handle, idle_s=10))
    seen = json.loads((tmp_path / "hrecord.json").read_text())
    assert seen["hermes_home"].startswith(str(home)) and seen["home"] == str(home)
    assert (
        "mcp_servers" in seen["config"]
        and "ddflow" in seen["config"]
        and "lane-7" in seen["config"]
    )
    assert seen["cwd"] == str(wt)  # the lane's worktree, never the operator's checkout
    assert "lane-7" in seen["query"]  # the task and identity arrive in the query FILE
    assert list(real.iterdir()) == []
    r.driver.stop(r.handle)
    r.release()
    PR.resolve("hermes", repo).cleanup(home)
    assert not (home / PR.PRIVATE_DIR).exists()


def test_the_stream_becomes_started_tool_settled_with_the_tokens(tmp_path, tree):
    r = _launch(tmp_path, tree)
    assert isinstance(r, LN.Launched), r
    evs = list(r.driver.events(r.handle, idle_s=10))
    assert [e.event for e in evs] == ["started", "tool", "settled"], evs
    assert evs[1].fields["name"] == "mcp__ddflow__ddflow_brief"
    assert evs[2].fields["tokens"] == 7 and evs[2].fields["text"] == "done"
    r.driver.stop(r.handle)
    r.release()
    PR.resolve("hermes", tree[0]).cleanup(tree[2])


def test_exit_75_ends_the_lane_transient_and_a_plain_failure_a_crash(tmp_path, tree):
    from ddflow.adapters import lanes as L
    from ddflow.services.lanes import ended as EN

    r = _launch(tmp_path, tree, code=75)
    assert isinstance(r, LN.Launched), r
    list(r.driver.events(r.handle, idle_s=10))
    st = r.driver.status(r.handle)
    assert st.exit_code == 75 and EN.classify(st) == "transient"
    assert EN.classify(L.LaneStatus(state="failed", exit_code=1)) == "crash"
    r.driver.stop(r.handle)
    r.release()
    PR.resolve("hermes", tree[0]).cleanup(tree[2])
