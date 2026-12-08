"""P-agent-parity.continuation.plugins: continuation for kilo and opencode through the project
plugin, and the driver re-invoke answer for a harness that has no hook to keep it going."""

from __future__ import annotations

import json
import os
import shlex
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest
from _cli_helpers import run_cli

from ddflow.services import continuation as CS
from ddflow.services import harnessreg as HR
from ddflow.services.swarm import projectplugin as PP

AGENT = "plug-agent"


def test_the_plugin_and_driver_mechanisms_have_replies():
    assert json.loads(CS.emit("plugin-idle-prompt", "go on")) == {"continue": "go on"}
    assert json.loads(CS.emit("external-driver", "go on")) == {"reinvoke": "go on"}
    assert CS.emit("none", "x") is None and CS.emit("followup-message", "x") is None


@pytest.mark.parametrize("hid", ["kilo", "opencode"])
def test_kilo_and_opencode_declare_the_plugin_mechanism_with_sources(hid):
    h = HR.get(hid)
    assert h.continuation is not None and not h.continuation.none
    assert h.continuation.mechanism == "plugin-idle-prompt"
    assert h.facts["continuation.mechanism"]["s"] in ("verified", "documented")
    assert h.facts["continuation.mechanism"]["src"]


def _hook(repo: Path, event: str, payload: dict, harness: str) -> tuple[int, str, str]:
    p = subprocess.run(
        [sys.executable, "-m", "ddflow", "--repo", str(repo), "--agent", AGENT, "hooks", "run",
         event, "--harness", harness],
        input=json.dumps(payload), capture_output=True, text=True, cwd=repo, timeout=300,
        env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1])},
    )  # fmt: skip
    return p.returncode, p.stdout, p.stderr


@pytest.fixture
def proj(repo, monkeypatch, tmp_path):
    monkeypatch.delenv("DDFLOW_AGENT", raising=False)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    (tmp_path / "gitconfig").write_text("[user]\n\tname = t\n\temail = t@example.com\n")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    run_cli(repo, "init")
    run_cli(repo, "task", "add", "X-1", "--title", "work", "--globs", "src/x/*.py")
    return repo


@pytest.mark.parametrize("hid", ["kilo", "opencode"])
def test_a_stop_with_ready_work_replies_with_the_continue_prompt(proj, hid):
    code, out, err = _hook(proj, "stop", {"session_id": "s-1", "cwd": str(proj)}, hid)
    assert code == 0, err
    got = json.loads(out)
    assert "ddflow --agent plug-agent claim X-1" in got["continue"], got


@pytest.mark.parametrize("hid", ["kilo", "opencode"])
def test_an_empty_queue_and_a_missing_session_stay_silent(proj, hid):
    code, out, _err = _hook(proj, "stop", {"cwd": str(proj)}, hid)  # no session id
    assert code == 0 and out.strip() == ""
    run_cli(proj, "remove", "X-1")
    code, out, _err = _hook(proj, "stop", {"session_id": "s-2", "cwd": str(proj)}, hid)
    assert code == 0 and out.strip() == ""


def test_the_cap_bounds_the_plugin_continuations(proj):
    run_cli(proj, "config", "continuation.max_consecutive", "2", "--local")
    replies = [
        _hook(proj, "stop", {"session_id": "s-3", "cwd": str(proj)}, "kilo")[1].strip()
        for _ in range(4)
    ]
    assert sum(1 for r in replies if r.startswith("{")) == 2, replies


_STOP_DRIVER = """
import { pathToFileURL } from "node:url";
const mod = await import(pathToFileURL(process.argv[2]).href);
const calls = [];
const ctx = { directory: "/proj", client: { session: { promptAsync: async (a) => calls.push(a) } } };
const h = await mod.DdflowProjectHook(ctx);
await h.event({ event: { type: "session.idle", properties: { sessionID: "s1" } } });
console.log(JSON.stringify(calls));
"""


def _idle_calls(tmp_path: Path, reply: str) -> list:
    """Run the rendered plugin under node with a fake ddflow that answers the stop with ``reply``."""
    fake = tmp_path / "fake-ddflow"
    asked = tmp_path / "asked"
    fake.write_text(
        f"#!/bin/sh\necho \"$*\" >> {shlex.quote(str(asked))}\ncat >/dev/null\ncat <<'EOF'\n"
        + reply
        + "\nEOF\n"
    )
    fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
    plugin = tmp_path / "plugin.mjs"
    plugin.write_text(PP.render([{"argv": [str(fake)]}], "kilo", {"stop": "session.idle"}))
    driver = tmp_path / "run.mjs"
    driver.write_text(_STOP_DRIVER)
    got = subprocess.run(["node", str(driver), str(plugin)], capture_output=True, text=True,
                         timeout=60)  # fmt: skip
    assert got.returncode == 0, got.stderr
    # the plugin asked ddflow for the stop reply of this harness, not for some other event
    assert asked.read_text().strip() == "stop --harness kilo"
    asked.unlink()
    return json.loads(got.stdout)


@pytest.mark.skipif(shutil.which("node") is None, reason="node is needed to run the plugin")
def test_the_reply_the_emitter_writes_is_the_one_the_plugin_re_prompts_with(tmp_path):
    """The REAL emitter reply reaches promptAsync, also below a spaced base directory.

    Regression for B-test-fake-script-unquoted-path.
    """
    tmp_path = tmp_path / "base temp dir with spaces"
    tmp_path.mkdir()
    calls = _idle_calls(tmp_path, CS.emit("plugin-idle-prompt", "go on"))
    assert calls == [{"path": {"id": "s1"}, "body": {"parts": [{"type": "text", "text": "go on"}]}}]
    for silent in ("", "{}", '{"continue": 5}', '{"reinvoke": "go on"}', "not json"):
        assert _idle_calls(tmp_path, silent) == [], silent
