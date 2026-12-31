"""B50054d14aa: opencode 2.x loads a plugin only from a default export ``{id, setup}`` and has its
own hook API; 1.x (and kilo) takes ``default.server``. Both plugin templates must satisfy both.

The fake host below is the 2.4.1 contract as read and observed on the installed binary: tool
calls arrive at ``ctx.tool.hook("execute.before")`` as ``{tool, input, sessionID}`` with the
shell tool named ``shell``; a throw there refuses the call."""

from __future__ import annotations

import json
import shutil
import subprocess

import pytest

from ddflow.services.swarm import lanehooks_plugin as LP
from ddflow.services.swarm import projectplugin as PP

needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="node runs the plugin")

EVENTS = {
    "session_start": "session.created",
    "prompt": "chat.message",
    "pre_tool": "tool.execute.before",
    "pre_compact": "experimental.session.compacting",
    "stop": "session.idle",
    "session_end": "session.deleted",
}

#: The stand-in check: logs "<last argv word before --harness>\t<payload>", refuses a FORBIDDEN
#: call with exit 2, and answers stop with a continuation.
_FAKE = r"""
const fs = require("fs");
const args = process.argv.slice(3);
const input = fs.readFileSync(0, "utf8");
const at = args.indexOf("--harness");
const event = at > 0 ? args[at - 1] : "lane";
fs.appendFileSync(process.argv[2], event + "\t" + input + "\n");
if (event === "stop") process.stdout.write(JSON.stringify({ continue: "go on" }));
if (event === "pre_compact") process.stdout.write("NOTE");
if ((event === "pre_tool" || event === "lane") && input.includes("FORBIDDEN")) {
  process.stderr.write("refused by ddflow");
  process.exit(2);
}
"""

_HOST = """
import { pathToFileURL } from "node:url";
const mod = await import(pathToFileURL(process.argv[2]).href);
const plugin = mod.default;
const out = { id: plugin && plugin.id, setup: typeof (plugin && plugin.setup),
              server: typeof (plugin && plugin.server), errors: {}, prompts: [] };
if (out.setup === "function") {
  const hooks = {};
  let drop;
  const dropped = new Promise((r) => (drop = r));
  const events = async function* () {
    yield { type: "session.created", data: { sessionID: "s1" } };
    await dropped;
    yield { type: "session.deleted", data: { sessionID: "s1" } };
  };
  await plugin.setup({
    location: { directory: "/proj" },
    tool: { hook: async (n, f) => { hooks["tool." + n] = f; } },
    session: {
      hook: async (n, f) => { hooks["session." + n] = f; },
      prompt: async (a) => out.prompts.push(a),
    },
    event: { subscribe: events },
  });
  const call = async (name, command) => {
    try {
      await hooks["tool.execute.before"]({ tool: "shell", sessionID: "s1", input: { command } });
      out.errors[name] = "";
    } catch (e) { out.errors[name] = e.message; }
  };
  await call("bad", "echo FORBIDDEN");
  await call("good", "echo fine");
  if (hooks["session.prompt"]) {
    await hooks["session.prompt"]({ sessionID: "s1", prompt: { text: "hi" } });
    await hooks["session.experimental.idle"]({ sessionID: "s1", background: [] });
    await hooks["session.prompt"]({ sessionID: "s1", prompt: { text: "go on" } });
    out.hooks = Object.keys(hooks).sort();
  }
  drop();
  await new Promise((r) => setTimeout(r, 0));
}
console.log(JSON.stringify(out));
"""

#: The 1.x route: what the plugin sends comes back through chat.message, during the send. The
#: second send fails; then the operator types the same words.
_V1 = """
import { pathToFileURL } from "node:url";
const mod = await import(pathToFileURL(process.argv[2]).href);
let h, sends = 0;
const say = (text) => h["chat.message"]({ sessionID: "s1" }, { parts: [{ type: "text", text }] });
const idle = () => h.event({ event: { type: "session.idle", properties: { sessionID: "s1" } } });
const promptAsync = async ({ body }) => {
  if (++sends === 2) throw new Error("gone");
  await say(body.parts[0].text);
};
h = await mod.default.server({ directory: "/proj", client: { session: { promptAsync } } });
await idle();
await idle();
await say("go on");
console.log(JSON.stringify({ sends }));
"""


def _fake(tmp_path):
    fake = tmp_path / "fake.cjs"
    fake.write_text(_FAKE)
    return [shutil.which("node"), str(fake), str(tmp_path / "log")]


def _drive(tmp_path, text, script=_HOST):
    plugin = tmp_path / "plugin.mjs"
    plugin.write_text(text)
    driver = tmp_path / "host.mjs"
    driver.write_text(script)
    got = subprocess.run(["node", str(driver), str(plugin)], capture_output=True, text=True,
                         timeout=60)  # fmt: skip
    assert got.returncode == 0, got.stderr
    return json.loads(got.stdout) if got.stdout.strip() else {}


def _log(tmp_path):
    rows = (tmp_path / "log").read_text().splitlines()
    return [(r.split("\t")[0], json.loads(r.split("\t", 1)[1])) for r in rows]


@needs_node
def test_lane_plugin_loads_in_opencode_2_and_refuses(tmp_path):
    out = _drive(tmp_path, LP.render(_fake(tmp_path), "lane-1"))
    assert (out["id"], out["setup"], out["server"]) == ("ddflow-lane-hook", "function", "function")
    assert out["errors"] == {"bad": "refused by ddflow", "good": ""}
    _, payload = _log(tmp_path)[0]
    assert payload == {"tool_name": "shell", "tool_input": {"command": "echo FORBIDDEN"},
                       "cwd": "/proj"}  # fmt: skip


@needs_node
def test_project_plugin_loads_in_opencode_2_and_routes_every_event(tmp_path):
    out = _drive(tmp_path, PP.render([{"argv": _fake(tmp_path)}], "opencode", EVENTS))
    assert (out["id"], out["setup"], out["server"]) == (
        "ddflow-project-hook",
        "function",
        "function",
    )
    assert out["errors"] == {"bad": "refused by ddflow", "good": ""}
    assert out["prompts"] == [{"sessionID": "s1", "text": "go on"}]
    assert out["hooks"] == ["session.experimental.idle", "session.prompt", "tool.execute.before"]
    rows = _log(tmp_path)
    seen = [event for event, _ in rows]
    assert seen.count("session_start") == 1 and "session_end" in seen
    # the plugin's own continuation is not the operator speaking: it would reset the cap
    assert [p["prompt"] for e, p in rows if e == "prompt"] == ["hi"]


#: opencode 2.x prepares a summary in the background (the ``compaction`` hook) and puts it in place
#: later (``session.compaction.ended``) or never. ``steps`` lists what happens.
_COMPACTS = """
import { pathToFileURL } from "node:url";
const mod = await import(pathToFileURL(process.argv[2]).href);
const steps = __STEPS__;
const hooks = {}, queue = [];
let wake = () => {};
const events = async function* () {
  for (;;) {
    while (queue.length) yield queue.shift();
    await new Promise((r) => (wake = r));
  }
};
await mod.default.setup({
  location: { directory: "/proj" },
  tool: { hook: async () => {} },
  session: { hook: async (n, f) => { hooks[n] = f; }, prompt: async () => {} },
  event: { subscribe: events },
});
for (const step of steps) {
  if (step !== "prepare") {
    const data = { sessionID: "s1", reason: "auto", text: "sum" };
    queue.push({ type: "session.compaction." + step, data });
    wake();
  } else if (hooks.compaction) await hooks.compaction({ sessionID: "s1", system: [] });
  await new Promise((r) => setTimeout(r, 0));
}
process.exit(0);
"""


@needs_node
@pytest.mark.parametrize(
    ("steps", "noted"),
    [
        (["prepare"], 0),
        (["prepare", "prepare", "ended"], 1),
        (["started", "prepare", "ended"], 1),
        (["started", "prepare", "failed"], 0),
        (["prepare", "ended", "prepare", "ended"], 2),
    ],
    ids=["never applied", "prepared twice", "at once", "failed", "two"],
)
def test_a_compaction_is_noted_when_it_is_applied(tmp_path, steps, noted):
    """B665d00fbe3: the note stood at 17:41, when the summary was prepared; it was used at 19:08."""
    (tmp_path / "log").write_text("")
    text = PP.render([{"argv": _fake(tmp_path)}], "opencode", {"pre_compact": "x"})
    _drive(tmp_path, text, _COMPACTS.replace("__STEPS__", json.dumps(steps)))
    want = {"session_id": "s1", "cwd": "/proj", "trigger": "auto"}
    assert _log(tmp_path) == [("pre_compact", want)] * noted


@needs_node
def test_project_plugin_1x_does_not_report_its_own_continuation_as_a_prompt(tmp_path):
    out = _drive(tmp_path, PP.render([{"argv": _fake(tmp_path)}], "kilo", EVENTS), _V1)
    assert out == {"sends": 2}
    # the echo of the first send is not reported; after the failed send, the operator's is
    assert [p["prompt"] for e, p in _log(tmp_path) if e == "prompt"] == ["go on"]


#: Kilo 7.8.40 also calls ``setup``, with a context that has no tool, session or event.
_KILO_SETUP = """
import { pathToFileURL } from "node:url";
const mod = await import(pathToFileURL(process.argv[2]).href);
const said = [];
console.error = (line) => said.push(String(line));
await mod.default.setup({ options: {}, agent: {}, catalog: {}, plugin: {} });
console.log(JSON.stringify({ said }));
"""


@needs_node
@pytest.mark.parametrize("which", ["lane", "project"])
def test_setup_stays_out_of_the_way_in_kilo(tmp_path, which):
    text = (
        LP.render(_fake(tmp_path), "lane-1")
        if which == "lane"
        else PP.render([{"argv": _fake(tmp_path)}], "kilo", EVENTS)
    )
    assert _drive(tmp_path, text, _KILO_SETUP) == {"said": []}
