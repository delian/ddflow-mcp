"""WF-hooks-drift-doctor: `ddflow doctor` and the brief name stale or missing harness
hooks, and `ddflow upgrade --apply` re-installs a managed hook block whose stamp is older
than the running version.

The falsifier: a settings file with a 0.2.4-stamped PreToolUse block and no Stop hook
prints NOTHING about it in `ddflow doctor` today. This test is the regression that fails
against the unfixed code and passes after it.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest
from conftest import run_cli

from ddflow.infra.log import running_version
from ddflow.services import claudehooks as CH

OLD = Path(__file__).parent / "fixtures" / "releases" / "0.1.3" / "project"


@pytest.fixture
def adopted(tmp_path: Path) -> Path:
    """A project adopted for claude (the 0.1.3 fixture has the claude-code delta), as a
    git repository, with every claude hook installed at the CURRENT version."""
    r = tmp_path / "proj"
    shutil.copytree(OLD, r)
    subprocess.run(["git", "init", "-q", "-b", "main", str(r)], check=True)
    for k, v in (("user.email", "t@e.com"), ("user.name", "T"), ("commit.gpgsign", "false")):
        subprocess.run(["git", "-C", str(r), "config", k, v], check=True)
    subprocess.run(["git", "-C", str(r), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(r), "commit", "-qm", "old"], check=True)
    code, _out, err = run_cli(r, "hooks", "install", "--claude")
    assert code == 0, err
    return r


def _settings(repo: Path) -> dict:
    return json.loads((repo / ".claude" / "settings.json").read_text())


def _restamp_pre_tool_old_and_drop_stop(repo: Path) -> None:
    """Leave exactly ONE drift of each kind: the PreToolUse hook stamped 0.2.4 (older),
    and the Stop hook gone (missing)."""
    data = _settings(repo)
    pre = CH.spec("claude", "pre-tool")
    region = CH._region(pre.marker)
    body = "ddflow hooks run pre_tool --harness claude || true"
    stale_block = region.render(body, version="0.2.4")
    for group in data["hooks"]["PreToolUse"]:
        for hook in group.get("hooks", []):
            if "hooks run pre_tool" in str(hook.get("command", "")):
                hook["command"] = stale_block
    kept = [
        h
        for g in data["hooks"].get("Stop", [])
        for h in g.get("hooks", [])
        if "hooks run stop" not in h.get("command", "")
    ]
    if kept:
        data["hooks"]["Stop"] = [{"matcher": "", "hooks": kept}]
    else:
        data["hooks"].pop("Stop", None)
    (repo / ".claude" / "settings.json").write_text(json.dumps(data, indent=2) + "\n")


def test_drift_state_reports_older_and_missing(adopted: Path) -> None:
    _restamp_pre_tool_old_and_drop_stop(adopted)
    assert CH.drift_state(adopted, CH.spec("claude", "pre-tool")) == "older"
    assert CH.drift_state(adopted, CH.spec("claude", "stop")) == "missing"
    assert CH.drift_state(adopted, CH.spec("claude", "session-start")) == "current"


def test_doctor_and_brief_name_stale_or_missing_hooks(adopted: Path) -> None:
    """The falsifier: `ddflow doctor` prints ONE line naming the stale and missing hook,
    with the count against the running version (the brief renders the same line from the one
    `hook_drift_lines` source)."""
    _restamp_pre_tool_old_and_drop_stop(adopted)
    running = running_version()

    code, out, _err = run_cli(adopted, "doctor")
    assert code == 0, out
    assert "2 harness hook(s) older than ddflow" in out
    assert f"older than ddflow {running} or missing" in out
    assert "(ddflow hooks install --harness claude)" in out

    assert (
        "2 harness hook(s) older than ddflow "
        + running
        + " or missing (ddflow hooks install --harness claude)"
        in CH.hook_drift_lines(adopted, {"claude"})
    )


def test_upgrade_plan_flags_the_older_stamp_and_apply_restamps(adopted: Path) -> None:
    from ddflow.services import claudehooks as CH2
    from ddflow.services import upgrade_plan as UP

    _restamp_pre_tool_old_and_drop_stop(adopted)
    cfg = None  # default refresh policy = propose
    got = list(UP.hook_items(adopted, cfg))
    ids = {i["id"] for i in got}
    assert "hooks:stale:claude:pre-tool" in ids, got
    assert "hooks:missing:claude:stop" in ids, got

    code, out, _err = run_cli(adopted, "upgrade", "--apply", "hooks")
    assert code == 0, out
    assert "[applied] hooks:stale:claude:pre-tool" in out
    assert CH2.drift_state(adopted, CH2.spec("claude", "pre-tool")) == "current"
    assert CH2.drift_state(adopted, CH2.spec("claude", "stop")) == "current"


def test_refresh_on_upgrade_off_drops_apply_but_doctor_still_reports(adopted: Path) -> None:
    from ddflow.config import Config
    from ddflow.services import upgrade_plan as UP

    _restamp_pre_tool_old_and_drop_stop(adopted)
    cfg = Config.load(adopted)
    cfg.hooks.refresh_on_upgrade = "off"
    got = list(UP.hook_items(adopted, cfg))
    assert not any(i["id"].startswith(("hooks:stale:", "hooks:missing:")) for i in got)

    _code, out, _err = run_cli(adopted, "doctor")
    assert "older than ddflow" in out  # reporting is not gated by the policy
