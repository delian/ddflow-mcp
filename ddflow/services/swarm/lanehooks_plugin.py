"""The lane-private pre-tool plugin for opencode-style harnesses (kilo, opencode) (SW-lane-hooks).

Executable code, so it is shown to the operator as a diff and approved once per TEMPLATE
(``digest``), not per lane: the lane-specific values (the check argv, the lane identity and the
wait) are the only substitutions, and they are data (JSON literals), never code. The plugin does one
thing: before a tool runs it hands the call to the check command and throws when that exits 2
(the opencode block mode, descriptor ``block = "throw"``). It lives in the lane's home, never
in the project.
"""

from __future__ import annotations

import json
import re

from ...config_sections.hooks import HooksConfig
from ...core.digest import content_digest

#: Bump when the template text changes: an approval names the digest of the TEMPLATE.
VERSION = 3
FILE_NAME = "ddflow-lane-hook.js"
_ARGV, _AGENT = "__DDFLOW_ARGV__", "__DDFLOW_AGENT__"
_TIMEOUT = "__DDFLOW_TIMEOUT__"

TEMPLATE = """// ddflow lane pre-tool hook v3 -- lane-private; written and removed by ddflow swarm lanehooks.
// Before a tool runs, ask the lane's lease check; a refusal (exit 2) throws, which blocks the call.
// A check that cannot run allows the call (fails open), as ddflow's other hooks do.
import { spawnSync } from "node:child_process";

const ARGV = __DDFLOW_ARGV__;
const AGENT = __DDFLOW_AGENT__;
const TIMEOUT_MS = __DDFLOW_TIMEOUT__;

// Throws when the check refuses the call; returns when it allows it.
function check(tool, args, cwd) {
  const r = spawnSync(ARGV[0], ARGV.slice(1), {
    input: JSON.stringify({ tool_name: tool, tool_input: args || {}, cwd }),
    encoding: "utf8",
    env: { ...process.env, DDFLOW_AGENT: AGENT },
    timeout: TIMEOUT_MS,
    killSignal: "SIGKILL", // a check that ignores SIGTERM would hold the call all the same
  });
  if (r.error && r.error.code === "ETIMEDOUT") {
    const waited = TIMEOUT_MS / 1000 + " s";
    console.error("ddflow lane hook: no answer from the check within " + waited + "; the call is allowed (not checked).");
    return;
  }
  if (r.error || r.status === null) {
    console.error("ddflow lane hook: the check could not run; the call is allowed (not checked).");
    return;
  }
  if (r.status === 2) throw new Error((r.stderr || "").trim() || "ddflow lane hook: refused");
}

// kilo and opencode 1.x: a plugin is a function returning its hooks.
export const DdflowLaneHook = async (ctx) => ({
  "tool.execute.before": async (input, output) => {
    check(input.tool, output.args, (ctx && (ctx.worktree || ctx.directory)) || process.cwd());
  },
});

// opencode 2.x loads only a default export with an id and a setup function; 1.x takes `server`.
export default {
  id: "ddflow-lane-hook",
  server: DdflowLaneHook,
  setup: async (ctx) => {
    if (!ctx.tool && !ctx.session) return; // kilo calls this too; there `server` does the work
    const cwd = (ctx && ctx.location && ctx.location.directory) || process.cwd();
    await ctx.tool.hook("execute.before", async (e) => check(e.tool, e.input, cwd));
  },
};
"""


def digest() -> str:
    """What the operator approves: the template with its placeholders, version included."""
    return content_digest(TEMPLATE, "sha256")


def render(argv: list[str], agent: str, timeout_s: int | None = None) -> str:
    """The plugin text for one lane: JSON literals substituted for the placeholders.
    ``timeout_s`` is how long one check is waited for (default: ``[hooks].plugin_timeout_s``)."""
    if (
        not isinstance(argv, list)
        or not argv
        or not all(isinstance(x, str) for x in argv)
        or not isinstance(agent, str)
        or not agent
    ):
        raise ValueError("the plugin needs the check argv and the lane identity")
    if timeout_s is None:  # the config default: one definition, `[hooks].plugin_timeout_s`
        timeout_s = HooksConfig().plugin_timeout_s
    if not isinstance(timeout_s, int) or isinstance(timeout_s, bool) or timeout_s < 1:
        raise ValueError("the plugin needs a timeout of at least one whole second")

    # json.dumps output is a valid JS literal except U+2028/2029 in old engines: escape them.
    def esc(v):
        text = json.dumps(v)
        return text.replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")

    values = {_ARGV: esc(list(argv)), _AGENT: esc(agent), _TIMEOUT: str(timeout_s * 1000)}
    # one pass: a value that contains a marker is never substituted again
    return re.sub("|".join(values), lambda m: values[m.group()], TEMPLATE)
