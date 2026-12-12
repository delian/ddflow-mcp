"""B2c2d789546: a kilo lane's edit was refused with an EMPTY lane name ("lane  holds no live lease").

Kilo loads two ddflow plugins in a lane: the lane-private one (`ddflow-lane-hook.js`, the lane's
identity baked in as `--agent=<lane>`) and the project one (`ddflow-project-hook.js`, which runs
`ddflow hooks run pre_tool --harness kilo` with NO `--agent`, the lane's identity travelling only
as `DDFLOW_AGENT`). `hooks run` handed the raw, empty `--agent` to the lease check instead of
resolving the identity, so a live lease read as "no lease" for a lane with the name blank.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_hook_lapsed_lease import _setup

from ddflow.api import setup as AS
from ddflow.services.swarm import lanehooks as LH
from ddflow.services.swarm import lanehooks_plugin as PL

LANE = "kilo-lan-kimi-test-abcd"
ROOT = Path(__file__).resolve().parents[1]


def _edit(harness: str, path: Path, cwd: Path) -> str:
    return json.dumps(
        {"session_id": "s1", "tool_name": "edit", "tool_input": {"filePath": str(path)},
         "cwd": str(cwd)}
    )  # fmt: skip


@pytest.mark.parametrize("harness", ["kilo", "opencode"])
def test_hooks_run_pre_tool_resolves_the_lane_from_the_environment(repo, cfg, monkeypatch, harness):
    monkeypatch.setenv("DDFLOW_AGENT", LANE)
    tree = _setup(repo, cfg, holder=LANE)  # the lane holds T1 (src/*) in its own tree
    monkeypatch.chdir(tree)
    outside = AS.hooks(
        repo, action="run", event="pre_tool", harness=harness, agent="",
        stdin=_edit(harness, Path("/etc/ddflow-outside.conf"), tree),
    ).data  # fmt: skip
    assert outside["result"] == "denied"
    assert f"lane {LANE}" in outside["note"], outside["note"]
    assert "no live lease" not in outside["note"], outside["note"]
    inside = AS.hooks(
        repo, action="run", event="pre_tool", harness=harness, agent="",
        stdin=_edit(harness, tree / "src" / "a.py", tree),
    ).data  # fmt: skip
    assert inside["result"] == "allowed", inside["note"]


def test_a_lane_without_a_lease_is_still_refused_by_name(repo, cfg, monkeypatch):
    monkeypatch.setenv("DDFLOW_AGENT", LANE)
    tree = _setup(repo, cfg, holder="someone-else")  # the lane itself holds nothing
    monkeypatch.chdir(tree)
    data = AS.hooks(
        repo, action="run", event="pre_tool", harness="kilo", agent="",
        stdin=_edit("kilo", tree / "src" / "a.py", tree),
    ).data  # fmt: skip
    assert data["result"] == "denied" and f"lane {LANE} holds no live lease" in data["note"]


_NODE = """import { pathToFileURL } from "node:url";
const mod = await import(pathToFileURL(process.argv[2]).href);
const host = { directory: process.argv[3], worktree: process.argv[3] };
const hooks = await Object.values(mod)[0](host);
try {
  await hooks["tool.execute.before"]({ tool: "edit", sessionID: "s" },
                                     { args: { filePath: process.argv[4] } });
  process.exit(0);
} catch (e) { process.stderr.write(String(e.message)); process.exit(2); }
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="node is needed to run the plugin")
@pytest.mark.parametrize("harness", ["kilo", "opencode"])
def test_the_rendered_lane_plugin_judges_an_edit_by_the_lanes_lease(
    repo, cfg, tmp_path, monkeypatch, harness
):
    """Coverage of the lane-private plugin (its baked `--agent=` was never the faulty path, so
    this stays green on the unfixed code; the regression guards are the `hooks run` tests)."""
    tree = _setup(repo, cfg, holder=LANE)
    home = tmp_path / "lane-home"
    home.mkdir()
    row = {"human": True, "digest": PL.digest(), "token_hash": "", "used_at": "", "user": "op"}
    state = SimpleNamespace(approvals={LH.consent_subject(harness): [row]})
    prepared = LH.prepare(repo, tree, home, harness, LANE, state=state)
    assert isinstance(prepared, LH.Prepared)
    plugin = tmp_path / "plugin.mjs"  # node reads ESM by extension
    plugin.write_text(prepared.files[0].read_text("utf-8"))
    driver = tmp_path / "run.mjs"
    driver.write_text(_NODE)
    env = {k: v for k, v in os.environ.items() if k != "DDFLOW_AGENT"}  # only the baked identity
    env["PYTHONPATH"] = os.pathsep.join([str(ROOT), env.get("PYTHONPATH", "")])

    def fire(rel: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [shutil.which("node"), str(driver), str(plugin), str(tree), str(tree / rel)],
            capture_output=True, text=True, env=env, timeout=120,
        )  # fmt: skip

    assert fire("src/a.py").returncode == 0
    refused = fire("docs/x.md")
    assert refused.returncode == 2
    assert f"lane {LANE}" in refused.stderr and "docs/x.md" in refused.stderr, refused.stderr
    assert "outside the item's lease globs" in refused.stderr, (
        refused.stderr
    )  # a lease verdict, not a crash
