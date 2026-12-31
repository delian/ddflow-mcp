"""fix-B-hook-plugin-blocks-client: the opencode and Kilo hook plugins checked every tool call with
``spawnSync``, which blocks the whole client, so parallel calls waited for each other's checks. The
check is now asynchronous: each call still waits for its own answer, and a refusal, a check that
cannot run and one that times out end as before. With it, B-project-plugin-timeout-sigterm: the
timeout holds against a check that ignores the polite stop, and no second launcher waits it again.

Each plugin is loaded in node, through both of its doors (1.x/Kilo ``server``, 2.x ``setup``)."""

from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _wait import scaled

from ddflow.adapters import proc as P
from ddflow.services.swarm import lanehooks_plugin as LP
from ddflow.services.swarm import projectplugin as PP

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="node runs the plugin")

_HOST = """
import { pathToFileURL } from "node:url";
import fs from "node:fs";
const [plugin, door, calls] = process.argv.slice(2);
const mod = await import(pathToFileURL(plugin).href);
const said = [];
console.error = (line) => said.push(String(line));
let before;
if (door === "server") {
  const hooks = await mod.default.server({ directory: "/proj" });
  before = (tool, args) => hooks["tool.execute.before"]({ tool }, { args });
} else {
  let fn;
  await mod.default.setup({
    location: { directory: "/proj" },
    tool: { hook: async (name, f) => { fn = f; } },
    session: { hook: async () => {} },
    event: { subscribe: async function* () {} },
  });
  before = (tool, args) => fn({ tool, input: args });
}
// as the client does it: the call starts only when its own hook has answered without a throw
const run = async (command) => {
  try {
    await before("bash", { command });
    return { command, started: true, error: "" };
  } catch (e) {
    return { command, started: false, error: e.message };
  }
};
const t0 = Date.now();
const done = await Promise.all(JSON.parse(calls).map(run));
console.log(JSON.stringify({ done, said, seconds: (Date.now() - t0) / 1000 }));
"""

#: Waits, then refuses a call whose command says so.
_CHECK = """
import json, sys, time
call = json.load(sys.stdin)
time.sleep(float(sys.argv[1]))
if "forbidden" in call["tool_input"].get("command", ""):
    sys.stderr.write("ddflow: refused: forbidden")
    sys.exit(2)
"""
_DEAF = "import signal,time\nsignal.signal(signal.SIGTERM, signal.SIG_IGN)\ntime.sleep(60)\n"
_PIPES = (
    "import subprocess,sys,time\n"
    "subprocess.Popen([sys.executable,'-c','import time; time.sleep(30)'])\ntime.sleep(30)\n"
)
KINDS = ["lane", "project"]
DOORS = ["server", "setup"]


def _python(code: str, *args: str) -> list[str]:
    return [sys.executable, "-c", code, *args]


def _plugin(tmp_path: Path, kind: str, argv: list[str], timeout_s: int = 60) -> Path:
    """The plugin of ``kind`` checking with ``argv`` (the project one appends its event words)."""
    if kind == "lane":
        text = LP.render(argv, "lane-1", timeout_s=timeout_s)
    else:
        text = PP.render(
            [{"argv": argv}], "opencode", {"pre_tool": "tool.execute.before"}, timeout_s=timeout_s
        )
    p = tmp_path / f"{kind}.mjs"
    p.write_text(text)
    return p


def _drive(tmp_path: Path, plugin: Path, door: str, commands: list[str]) -> dict:
    host = tmp_path / "host.mjs"
    host.write_text(_HOST)
    got = P.run(
        ["node", str(host), str(plugin), door, json.dumps(commands)],
        capture_output=True, text=True, timeout=scaled(40),
    )  # fmt: skip
    assert got.returncode == 0, got.stderr
    return json.loads(got.stdout)


@pytest.mark.parametrize("door", DOORS)
@pytest.mark.parametrize("kind", KINDS)
def test_five_parallel_calls_take_about_as_long_as_one(tmp_path, kind, door):
    plugin = _plugin(tmp_path, kind, _python(_CHECK, "3"))
    one = _drive(tmp_path, plugin, door, ["ls"])
    five = _drive(tmp_path, plugin, door, ["ls"] * 5)
    assert all(c["started"] for c in five["done"])
    # one after another they cannot take under 15 s, whatever the load: under 13 s they overlapped
    assert one["seconds"] >= 3 and five["seconds"] < 13, (one, five)


@pytest.mark.parametrize("door", DOORS)
@pytest.mark.parametrize("kind", KINDS)
def test_a_refusal_arrives_before_its_call_starts(tmp_path, kind, door):
    plugin = _plugin(tmp_path, kind, _python(_CHECK, "1"))
    got = _drive(tmp_path, plugin, door, ["ls", "forbidden a", "pwd", "forbidden b"])
    by = {c["command"]: c for c in got["done"]}
    for bad in ("forbidden a", "forbidden b"):
        assert not by[bad]["started"] and by[bad]["error"] == "ddflow: refused: forbidden"
    assert by["ls"]["started"] and by["pwd"]["started"]


@pytest.mark.parametrize("check", [_DEAF, _PIPES], ids=["ignores-sigterm", "child-holds-pipes"])
@pytest.mark.parametrize("kind", KINDS)
def test_the_timeout_holds_and_the_call_is_allowed(tmp_path, kind, check):
    plugin = _plugin(tmp_path, kind, _python(check), timeout_s=1)
    got = _drive(tmp_path, plugin, "server", ["ls"])
    assert got["done"][0]["started"] and 1 <= got["seconds"] < scaled(8), got
    if kind == "lane":
        assert "no answer from the check within 1 s" in got["said"][0]


@pytest.mark.parametrize("kind", KINDS)
def test_a_check_that_cannot_start_allows_the_call_as_before(tmp_path, kind):
    plugin = _plugin(tmp_path, kind, [str(tmp_path / "no-such-program")])
    got = _drive(tmp_path, plugin, "server", ["forbidden"])
    assert got["done"][0]["started"]
    if kind == "lane":
        assert "could not run" in got["said"][0]


def _two_launchers(tmp_path: Path, first: list[str], timeout_s: int) -> Path:
    refuse = _python(_CHECK, "0")
    p = tmp_path / "two.mjs"
    p.write_text(
        PP.render(
            [{"argv": first}, {"argv": refuse}],
            "opencode",
            {"pre_tool": "tool.execute.before"},
            timeout_s=timeout_s,
        )
    )
    return p


@pytest.mark.parametrize("first", ["cannot-start", "hangs"])
def test_the_next_launcher_is_asked_as_before(tmp_path, first):
    """A first launcher that could not start, or timed out, is no verdict: the next one is asked,
    and its refusal stands."""
    argv = [str(tmp_path / "no-such-program")] if first == "cannot-start" else _python(_DEAF)
    plugin = _two_launchers(tmp_path, argv, 1)
    got = _drive(tmp_path, plugin, "server", ["forbidden"])
    assert not got["done"][0]["started"]
    assert got["done"][0]["error"] == "ddflow: refused: forbidden"  # the second one's own words


@pytest.mark.parametrize("kind", KINDS)
def test_a_refusal_survives_much_output_on_both_streams(tmp_path, kind):
    """The blocking call allowed a megabyte on EACH stream."""
    loud = (
        "import sys\nsys.stdin.read()\nsys.stdout.write('o' * 700_000)\n"
        "sys.stderr.write('e' * 700_000)\nsys.exit(2)\n"
    )
    got = _drive(tmp_path, _plugin(tmp_path, kind, _python(loud)), "server", ["ls"])
    assert not got["done"][0]["started"] and got["done"][0]["error"] == "e" * 700_000


def test_only_the_tool_check_is_asynchronous():
    """A session end started without waiting could be lost when the client exits."""
    assert "spawnSync" not in LP.TEMPLATE
    assert "spawnSync(" in PP.TEMPLATE and 'killSignal: "SIGKILL"' in PP.TEMPLATE
    assert PP.VERSION == 7 and LP.VERSION == 4  # the text a person approves changed


@pytest.mark.parametrize("kind", KINDS)
def test_a_very_long_timeout_does_not_switch_the_check_off(tmp_path, kind):
    """A timer past 2^31 ms fires at once: every check would "time out" and every call be allowed."""
    plugin = _plugin(tmp_path, kind, _python(_CHECK, "1"), timeout_s=10_000_000)
    got = _drive(tmp_path, plugin, "server", ["forbidden"])
    assert not got["done"][0]["started"], got
