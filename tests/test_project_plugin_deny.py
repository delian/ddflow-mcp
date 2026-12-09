"""XA-project-plugin-deny: the project plugin routes pre_tool and a refusal (exit 2) throws.

Verified here: what ddflow PRINTS and EXITS WITH, and that the plugin text throws on an exit 2
of ``hooks run pre_tool``. NOT verified live (no agent client was run): that kilo/opencode
refuse the tool call the throw ends; the source for that is docs/ddflow/research (kilo 7.2.20,
"a throw in tool.execute.before blocks the tool and the text reaches the model") and the
descriptors keep `[facts."hooks.emitter"] s = "unverified"`.
"""

from __future__ import annotations

import json
import shlex
import shutil
import stat
import subprocess

import pytest

from ddflow.api import setup as AS
from ddflow.services import harnessreg as HR
from ddflow.services import hookio
from ddflow.services.swarm import projectplugin as PP

EVENTS = {
    "session_start": "session.created",
    "prompt": "chat.message",
    "pre_tool": "tool.execute.before",
    "pre_compact": "experimental.session.compacting",
    "stop": "session.idle",
    "session_end": "session.deleted",
}
#: The digest of the version-1 template (no pre_tool route): the revision must change it.
V1_DIGEST = "96fda3aed64e59f14fb3092b497252997164b04a7dd5bb7c41fb503ea5d3f898"


def test_the_template_revision_changes_the_digest_the_operator_approves():
    assert PP.VERSION >= 2 and PP.digest() != V1_DIGEST
    assert "pre_tool" in PP.ROUTED and "tool.execute.before" in PP.render(
        [{"argv": ["l"]}], "kilo", EVENTS
    )


@pytest.mark.parametrize("harness", ["kilo", "opencode"])
def test_descriptors_refuse_by_exit_two_and_mark_it_unverified(harness):
    h = HR.get(harness)
    assert h.hooks.deny == "exit2"
    assert h.facts["hooks.emitter"]["s"] == "unverified"
    plan = hookio.plan_for(harness)
    assert hookio.deny_exit_code(plan) == 2 and hookio.emit_deny(plan, "pre_tool", "x") == ""
    assert not hookio.native_door(plan.deny_dialect, h.facts)


@pytest.mark.parametrize("harness", ["kilo", "opencode"])
def test_hooks_run_pre_tool_refuses_a_forbidden_command_with_exit_two(repo, harness):
    stdin = json.dumps(
        {"session_id": "s1", "tool_name": "bash", "tool_input": {"command": "git push"},
         "cwd": str(repo)}
    )  # fmt: skip
    data = AS.hooks(repo, action="run", event="pre_tool", harness=harness, agent="lane-1",
                    stdin=stdin).data  # fmt: skip
    assert data["result"] == "denied" and data["note"]
    assert AS.refusal_exit(harness, data) == 2


def _drive(tmp_path, fake_body, extra_launch=()):
    fake = tmp_path / "fake-ddflow"
    fake.write_text("#!/bin/sh\n" + fake_body)
    fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
    plugin = tmp_path / "plugin.mjs"
    plugin.write_text(
        PP.render([*({"argv": [a]} for a in extra_launch), {"argv": [str(fake)]}], "kilo", EVENTS)
    )
    driver = tmp_path / "run.mjs"
    driver.write_text(
        """
import { pathToFileURL } from "node:url";
const mod = await import(pathToFileURL(process.argv[2]).href);
const h = await mod.DdflowProjectHook({ directory: "/proj" });
let thrown = null;
try {
  await h["tool.execute.before"]({ tool: "bash", sessionID: "s1" }, { args: { command: "git push" } });
} catch (e) { thrown = String(e.message); }
console.log(JSON.stringify({ thrown }));
"""
    )
    got = subprocess.run(["node", str(driver), str(plugin)], capture_output=True, text=True,
                         timeout=60)  # fmt: skip
    assert got.returncode == 0, got.stderr
    return json.loads(got.stdout)["thrown"]


needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="node runs the plugin")


@needs_node
def test_an_exit_two_throws_with_the_reason(tmp_path):
    body = 'cat >/dev/null; echo "ddflow: forbidden command" >&2; exit 2\n'
    assert _drive(tmp_path, body) == "ddflow: forbidden command"


@needs_node
def test_the_payload_is_the_canonical_pre_tool_stdin(tmp_path):
    """B-test-fake-script-unquoted-path: canonical stdin works below a spaced base directory."""
    tmp_path = tmp_path / "base temp dir with spaces"
    tmp_path.mkdir()
    log = tmp_path / "in.json"
    args_log = shlex.quote(str(log) + ".args")
    body = f'echo "$*" > {args_log}; cat > {shlex.quote(str(log))}; exit 0\n'
    assert _drive(tmp_path, body) is None
    sent = json.loads(log.read_text())
    assert sent == {"session_id": "s1", "tool_name": "bash",
                    "tool_input": {"command": "git push"}, "cwd": "/proj"}  # fmt: skip
    assert (tmp_path / "in.json.args").read_text().strip() == "pre_tool --harness kilo"


@needs_node
@pytest.mark.parametrize("code", [0, 1, 3])
def test_any_other_exit_allows_the_call(tmp_path, code):
    assert _drive(tmp_path, f"cat >/dev/null; exit {code}\n") is None


@needs_node
def test_a_ddflow_that_cannot_start_allows_the_call(tmp_path):
    assert _drive(tmp_path, "exit 0\n", extra_launch=["/nonexistent/x"]) is None
    plugin = tmp_path / "p2.mjs"
    plugin.write_text(PP.render([{"argv": ["/nonexistent/x"]}], "kilo", EVENTS))
    driver = tmp_path / "run.mjs"
    got = subprocess.run(["node", str(driver), str(plugin)], capture_output=True, text=True,
                         timeout=60)  # fmt: skip
    assert got.returncode == 0 and json.loads(got.stdout)["thrown"] is None


def test_no_pre_tool_event_in_the_descriptor_registers_no_handler():
    out = PP.render([{"argv": ["l"]}], "kilo", {"stop": "session.idle"})
    assert '"tool.execute.before"' not in out and "EVENTS.pre_tool" in PP.TEMPLATE
