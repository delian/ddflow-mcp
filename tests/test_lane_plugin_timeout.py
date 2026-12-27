"""B3bfba9f60b: the lane plugin ran the lease check with ``spawnSync`` and no timeout, so a check
that hung froze the client's tool call for good. It now waits ``[hooks].plugin_timeout_s``, then
lets the call go on (fails open, as the project plugin does) and says it was not checked."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys

import pytest

from ddflow.services.swarm import lanehooks as LH
from ddflow.services.swarm import lanehooks_plugin as LP

needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="node runs the plugin")

_HOST = """
import { pathToFileURL } from "node:url";
const mod = await import(pathToFileURL(process.argv[2]).href);
const said = [];
console.error = (line) => said.push(String(line));
const hooks = await mod.default.server({ directory: "/proj" });
let error = "";
try {
  await hooks["tool.execute.before"]({ tool: "bash" }, { args: { command: "echo" } });
} catch (e) { error = e.message; }
console.log(JSON.stringify({ error, said }));
"""

#: A check that never answers, and leaves a child holding its pipes (a wrapper that started one).
_HANG = [
    sys.executable,
    "-c",
    "import subprocess, sys, time\n"
    "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(20)'])\n"
    "time.sleep(20)\n",
]

#: A check that ignores the polite stop.
_DEAF = [
    sys.executable,
    "-c",
    "import signal, time\nsignal.signal(signal.SIGTERM, signal.SIG_IGN)\ntime.sleep(20)\n",
]


@needs_node
@pytest.mark.parametrize("check", [_HANG, _DEAF], ids=["hangs", "ignores-sigterm"])
def test_a_hung_check_is_given_up_on_and_said(tmp_path, check):
    plugin = tmp_path / "plugin.mjs"
    plugin.write_text(LP.render(check, "lane-1", timeout_s=1))
    host = tmp_path / "host.mjs"
    host.write_text(_HOST)
    got = subprocess.run(
        ["node", str(host), str(plugin)], capture_output=True, text=True, timeout=12
    )
    assert got.returncode == 0, got.stderr
    out = json.loads(got.stdout)
    assert out["error"] == ""
    assert len(out["said"]) == 1
    assert "did not answer within 1 s" in out["said"][0]
    assert "not checked" in out["said"][0]


def test_the_default_wait_is_the_config_knob():
    assert "const TIMEOUT_MS = 60000;" in LP.render(["x"], "lane-1")


@pytest.mark.parametrize("bad", [0, -1, True, 1.5])
def test_a_wait_that_is_no_positive_whole_number_is_refused(bad):
    with pytest.raises(ValueError):
        LP.render(["x"], "lane-1", timeout_s=bad)


@pytest.mark.parametrize("harness", ["kilo", "opencode"])
def test_a_launched_lane_gets_the_projects_wait(tmp_path, harness):
    repo = tmp_path / "repo"
    (repo / ".ddflow").mkdir(parents=True)
    (repo / ".ddflow" / "config.toml").write_text("[hooks]\nplugin_timeout_s = 7\n")
    plan = LH._plan(
        LH.strength(harness), tmp_path / "home", repo, "lane-1", tmp_path / "wt"
    )
    [text] = plan.files.values()
    assert "const TIMEOUT_MS = 7000;" in text
