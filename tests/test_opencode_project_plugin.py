"""XA-opencode-project-plugin: the project plugin that routes kilo/opencode events to ddflow."""

from __future__ import annotations

import json
import shlex
import shutil
import stat
import subprocess
from types import SimpleNamespace

import pytest

from ddflow.api.setup import hooks_agents as H
from ddflow.services import harnessreg as HR
from ddflow.services.swarm import projectplugin as PP

EVENTS = {
    "session_start": "session.created",
    "prompt": "chat.message",
    "pre_tool": "tool.execute.before",
    "pre_compact": "experimental.session.compacting",
    "stop": "session.idle",
    "session_end": "session.deleted",
}


def approved(harness, digest=None, human=True):
    row = {"human": human, "digest": digest or PP.digest(), "token_hash": "", "used_at": "",
           "user": "op"}  # fmt: skip
    return SimpleNamespace(approvals={PP.consent_subject(harness): [row]})


def test_render_values_are_data_not_code():
    out = PP.render(
        [{"argv": ['x\\"; throw 1; "']}], 'a"b', {"stop": "session.idle", "pre_tool": "t"}
    )
    assert json.dumps('x\\"; throw 1; "') in out and '"a\\"b"' in out
    assert "shell: true" not in PP.TEMPLATE and '"sh"' not in PP.TEMPLATE  # no shell
    assert '"stop": "session.idle"' in out and '"pre_tool": "t"' in out  # routed (v2)
    assert "post_tool" not in PP.render([{"argv": ["l"]}], "a", {"stop": "s", "post_tool": "x"})
    with pytest.raises(ValueError):
        PP.render([], "a", EVENTS)
    with pytest.raises(ValueError):
        PP.render([{"argv": ["l"]}], "a", {"post_tool": "t"})


def test_consent_is_digest_bound_and_person_only():
    assert PP.missing_consent("kilo", approved("kilo")) == ""
    assert PP.digest() in PP.missing_consent("kilo", None)
    assert PP.missing_consent("kilo", approved("kilo", digest="old"))
    assert PP.missing_consent("kilo", approved("kilo", human=False))
    assert PP.missing_consent("opencode", approved("kilo"))  # per harness


def test_install_is_refused_without_consent_and_writes_nothing(tmp_path):
    for hid, rel in (("kilo", ".kilo/plugin"), ("opencode", ".opencode/plugins")):
        out = H._harness_hooks(tmp_path, "install", hid)
        assert out.exit == 3 and PP.digest() in out.data["message"]
        assert not (tmp_path / rel).exists()


def test_install_and_uninstall_touch_only_our_file(tmp_path, monkeypatch):
    monkeypatch.setattr("ddflow.api.setup.hooks_plugin._load",
                        lambda repo, agent: (None, None, approved("kilo")))  # fmt: skip
    d = tmp_path / ".kilo" / "plugin"
    d.mkdir(parents=True)
    (d / "mine.js").write_text("// theirs\n")
    out = H._harness_hooks(tmp_path, "install", "kilo")
    assert out.exit == 0, out.data
    f = d / PP.FILE_NAME
    text = f.read_text()
    assert text.startswith(PP.MARKER) and '"session_end": "session.deleted"' in text
    assert H._harness_hooks(tmp_path, "install", "kilo").data["message"].startswith("the ddflow")
    assert H._harness_hooks(tmp_path, "uninstall", "kilo").exit == 0
    assert not f.exists() and (d / "mine.js").read_text() == "// theirs\n"
    f.write_text("// not ours\n")  # a foreign file with our name is never overwritten or removed
    assert H._harness_hooks(tmp_path, "install", "kilo").exit == 1
    assert H._harness_hooks(tmp_path, "uninstall", "kilo").exit == 1
    assert f.read_text() == "// not ours\n"


def test_descriptors_are_plugin_style_with_a_routable_event():
    for hid in ("kilo", "opencode"):
        h = HR.get(hid)
        assert h.hooks.style == "plugin"
        assert set(PP.ROUTED) & set(h.hooks.events)


_DRIVER = """
import { pathToFileURL } from "node:url";
const mod = await import(pathToFileURL(process.argv[2]).href);
const calls = [];
const ctx = { directory: "/proj", client: { session: { promptAsync: async (a) => calls.push(a) } } };
const h = await mod.DdflowProjectHook(ctx);
await h.event({ event: { type: "session.created", properties: { info: { id: "s1" } } } });
await h["chat.message"]({ sessionID: "s1" }, { parts: [{ type: "text", text: "hi" }, { type: "file" }] });
const comp = { context: [] };
await h["experimental.session.compacting"]({ sessionID: "s1" }, comp);
await h.event({ event: { type: "session.idle", properties: { sessionID: "s1" } } });
await h.event({ event: { type: "session.deleted", properties: { info: { id: "s1" } } } });
console.log(JSON.stringify({ calls, comp, keys: Object.keys(h) }));
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="node is needed to run the plugin")
def test_fake_harness_drives_every_event(tmp_path):
    """B-test-fake-script-unquoted-path: every event works below a spaced base directory."""
    tmp_path = tmp_path / "base temp dir with spaces"
    tmp_path.mkdir()
    log = tmp_path / "log.jsonl"
    fake = tmp_path / "fake-ddflow"
    fake.write_text(
        "#!/bin/sh\n"
        f'printf \'%s\\t%s\\n\' "$*" "$(cat)" >> {shlex.quote(str(log))}\n'
        'case "$1" in pre_compact) echo "NOTE";; stop) echo \'{"continue": "go on"}\';; esac\n'
    )
    fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
    plugin = tmp_path / "plugin.mjs"
    plugin.write_text(
        PP.render([{"argv": ["/nonexistent/x"]}, {"argv": [str(fake)]}], "kilo", EVENTS)
    )
    driver = tmp_path / "run.mjs"
    driver.write_text(_DRIVER)
    got = subprocess.run(["node", str(driver), str(plugin)], capture_output=True, text=True,
                         timeout=60)  # fmt: skip
    assert got.returncode == 0, got.stderr
    res = json.loads(got.stdout)
    rows = [ln.split("\t") for ln in log.read_text().splitlines()]
    assert [r[0] for r in rows] == [
        "session_start --harness kilo",
        "prompt --harness kilo",
        "pre_compact --harness kilo",
        "stop --harness kilo",
        "session_end --harness kilo",
    ]
    payloads = [json.loads(r[1]) for r in rows]
    assert all(p["session_id"] == "s1" and p["cwd"] == "/proj" for p in payloads)
    assert payloads[1]["prompt"] == "hi"
    assert res["comp"]["context"] == ["NOTE"]
    assert res["calls"] == [{"path": {"id": "s1"},
                             "body": {"parts": [{"type": "text", "text": "go on"}]}}]  # fmt: skip


@pytest.mark.skipif(shutil.which("node") is None, reason="node is needed to run the plugin")
def test_a_missing_ddflow_fails_open(tmp_path):
    plugin = tmp_path / "plugin.mjs"
    plugin.write_text(
        PP.render([{"argv": ["/nonexistent/x"]}, {"argv": ["false"]}], "kilo", EVENTS)
    )
    driver = tmp_path / "run.mjs"
    driver.write_text(_DRIVER)
    got = subprocess.run(["node", str(driver), str(plugin)], capture_output=True, text=True,
                         timeout=60)  # fmt: skip
    assert got.returncode == 0, got.stderr
    assert json.loads(got.stdout)["calls"] == []


def test_unknown_action_and_empty_dir_never_delete_or_write_in_the_root(tmp_path):
    from ddflow.api.setup import hooks_plugin as HP

    h = HR.get("kilo")
    f = tmp_path / ".kilo" / "plugin" / PP.FILE_NAME
    f.parent.mkdir(parents=True)
    f.write_text(PP.MARKER + "\n")
    assert HP.apply(tmp_path, h, "status").exit == 1 and f.exists()
    with pytest.raises(ValueError):
        PP.path_for(tmp_path, "")


def test_launchers_reach_the_real_hooks_run_command(tmp_path):
    """The fake-ddflow test cannot catch a wrong subcommand: run the REAL first launcher."""
    import os
    import subprocess

    from ddflow.api.setup import hooks_plugin as HP

    for c in HP.launchers():
        assert c["argv"][-2:] == ["hooks", "run"]
    first = HP.launchers()[0]
    got = subprocess.run(
        [*first["argv"], "session_start", "--harness", "kilo", "--dry-run"],
        input='{"session_id": "s1"}', capture_output=True, text=True, timeout=120, cwd=tmp_path,
        env={**os.environ, **first.get("env", {})},
    )  # fmt: skip
    assert got.returncode == 0, got.stderr
    assert "unknown event" not in got.stderr + got.stdout
