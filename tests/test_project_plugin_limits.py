"""B-project-plugin-limits: the hook timeout is a knob, and the install is create-exclusive.

Not covered here (stays a recorded limit): the plugin's own filesystem reads and the
uninstall's check-then-unlink still go straight to pathlib, as lanehooks does.
"""

from __future__ import annotations

import errno
import shutil
import stat
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from ddflow.api.setup import hooks_agents as H
from ddflow.config import Config
from ddflow.services.swarm import projectplugin as PP

EVENTS = {"stop": "session.idle", "session_start": "session.created"}


def test_the_timeout_is_a_hooks_knob_with_the_old_default():
    assert Config().hooks.plugin_timeout_s == 60


def test_render_carries_the_timeout_as_data_not_a_template_constant():
    assert "timeout: 60000" not in PP.TEMPLATE
    out = PP.render([{"argv": ["l"]}], "kilo", EVENTS, timeout_s=5)
    assert "const TIMEOUT_MS = 5000;" in out
    assert "const TIMEOUT_MS = 60000;" in PP.render([{"argv": ["l"]}], "kilo", EVENTS)


@pytest.mark.parametrize("bad", [0, -1, 1.5, "5", True])
def test_a_bad_timeout_is_refused_not_rendered(bad):
    with pytest.raises(ValueError, match="timeout"):
        PP.render([{"argv": ["l"]}], "kilo", EVENTS, timeout_s=bad)


def test_install_writes_the_configured_timeout(tmp_path, monkeypatch):
    cfg = SimpleNamespace(hooks=SimpleNamespace(plugin_timeout_s=7))
    row = {"human": True, "digest": PP.digest(), "token_hash": "", "used_at": "", "user": "op"}
    state = SimpleNamespace(approvals={PP.consent_subject("kilo"): [row]})
    monkeypatch.setattr(
        "ddflow.api.setup.hooks_plugin._load", lambda repo, agent: (None, cfg, state)
    )
    assert H._harness_hooks(tmp_path, "install", "kilo").exit == 0
    text = (tmp_path / ".kilo" / "plugin" / PP.FILE_NAME).read_text()
    assert "const TIMEOUT_MS = 7000;" in text


@pytest.mark.skipif(shutil.which("node") is None, reason="node is needed to run the plugin")
def test_a_hook_slower_than_the_timeout_is_cut_and_fails_open(tmp_path):
    fake = tmp_path / "fake-ddflow"
    fake.write_text("#!/bin/sh\nsleep 20\n")
    fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
    plugin = tmp_path / "plugin.mjs"
    plugin.write_text(PP.render([{"argv": [str(fake)]}], "kilo", EVENTS, timeout_s=1))
    driver = tmp_path / "run.mjs"
    driver.write_text(
        'import { pathToFileURL } from "node:url";\n'
        "const m = await import(pathToFileURL(process.argv[2]).href);\n"
        'const h = await m.DdflowProjectHook({ directory: "/p" });\n'
        'await h.event({ event: { type: "session.created", properties: {} } });\n'
        'console.log("done");\n'
    )
    start = time.monotonic()
    got = subprocess.run(["node", str(driver), str(plugin)], capture_output=True, text=True,
                         timeout=60)  # fmt: skip
    assert got.returncode == 0 and got.stdout.strip() == "done", got.stderr
    assert time.monotonic() - start < 15


def test_a_foreign_file_that_appears_after_the_check_is_never_overwritten(tmp_path, monkeypatch):
    target = tmp_path / ".kilo" / "plugin" / PP.FILE_NAME
    target.parent.mkdir(parents=True)
    target.write_text("// theirs\n")
    monkeypatch.setattr(PP, "installed", lambda path: False)  # the check ran before the file came
    with pytest.raises(FileExistsError):
        PP.install(target, PP.TEMPLATE)
    assert target.read_text() == "// theirs\n"


def test_a_parallel_install_of_the_same_plugin_is_idempotent_not_an_error(tmp_path, monkeypatch):
    target = tmp_path / ".kilo" / "plugin" / PP.FILE_NAME
    target.parent.mkdir(parents=True)
    target.write_text(PP.TEMPLATE)  # the other install won the create
    real = PP.installed
    calls = iter([False])  # this install saw the file absent
    monkeypatch.setattr(
        PP, "installed", lambda path: next(calls, None) if False else (next(calls, real(path)))
    )
    assert "already" in PP.install(target, PP.TEMPLATE)
    assert target.read_text() == PP.TEMPLATE


def test_a_parallel_install_with_other_text_refreshes_our_file_instead_of_failing(
    tmp_path, monkeypatch
):
    target = tmp_path / ".kilo" / "plugin" / PP.FILE_NAME
    target.parent.mkdir(parents=True)
    target.write_text(PP.TEMPLATE)  # ours, rendered with another timeout
    real = PP.installed
    calls = iter([False])
    monkeypatch.setattr(PP, "installed", lambda path: next(calls, real(path)))
    assert "updated" in PP.install(target, PP.TEMPLATE + "// newer\n")
    assert target.read_text().endswith("// newer\n")


def test_a_claimed_file_read_error_is_not_a_foreign_file(tmp_path, monkeypatch):
    """B-project-plugin-claim-read-error-as-foreign: both public operations propagate EIO."""
    real = Path.read_text

    def fail_claim_read(path, *args, **kwargs):
        if path.name.startswith(f".{PP.FILE_NAME}.claim-"):
            raise OSError(errno.EIO, "injected read failure")
        return real(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", fail_claim_read)
    for operation in ("install", "uninstall"):
        target = tmp_path / operation / PP.FILE_NAME
        target.parent.mkdir(parents=True)
        target.write_text(PP.TEMPLATE)
        try:
            if operation == "install":
                PP.install(target, PP.TEMPLATE + "// changed\n")
            else:
                PP.uninstall(target)
        except OSError as exc:
            assert type(exc) is OSError and exc.errno == errno.EIO, exc
        else:
            raise AssertionError(f"{operation} hid the read error")
        assert target.read_text(encoding="utf-8") == PP.TEMPLATE
        assert [p.name for p in target.parent.iterdir()] == [PP.FILE_NAME]
