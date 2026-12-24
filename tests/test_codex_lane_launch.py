"""FL-codex-exec-backend: a supervised Codex lane can be launched from an approved template.

The lane logs in with the operator's consented, read-only login files, may run with Codex's own
sandbox off ONLY inside a linked git worktree, and only when its template says so. Only the FAKE
codex of tests/test_descriptor_codex_headless.py runs: no real agent, no login, no network.
"""

# ruff: noqa: F811  (pytest fixtures imported from a sibling test)
from __future__ import annotations

import ctypes
import json
import os
import re
import shlex
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from lanes_fixture import T0, Log
from test_descriptor_codex_headless import FAKE
from test_lane_launch_generic import _env, request, tpl, tree  # noqa: F401  (fixtures)

from ddflow.adapters import toml as TOML
from ddflow.core.model import fold
from ddflow.services import harnessreg as HR
from ddflow.services.harnessv2 import DescriptorError
from ddflow.services.lanes import auth as AU
from ddflow.services.lanes import home_config as HC
from ddflow.services.lanes import launch as LN
from ddflow.services.lanes import launch_template as T
from ddflow.services.lanes import opencode as OC
from ddflow.services.lanes import prepare as PR
from ddflow.services.swarm import lanehooks as LH
from ddflow.services.swarm import lanehooks_check as CK

FULL = "danger-full-access"
LOGIN = "FAKE-CODEX-LOGIN"
FILES = ["~/.codex/auth.json"]


@pytest.fixture
def real_home(tmp_path, monkeypatch):
    home = tmp_path / "real-home"
    (home / ".codex").mkdir(parents=True)
    (home / ".codex" / "auth.json").write_text(LOGIN)
    monkeypatch.setenv("HOME", str(home))
    return home


def _confines() -> bool:
    """Linux x86_64 with Landlock ABI 4: a full_access lane starts nowhere else."""
    if sys.platform != "linux" or os.uname().machine != "x86_64":
        return False
    return ctypes.CDLL(None).syscall(444, None, 0, 1) >= 4  # landlock_create_ruleset: its ABI


confined = pytest.mark.skipif(not _confines(), reason="this host cannot confine a lane")


def cx(**kw) -> T.Template:
    base = {"name": "cx", "harness": "codex", "route": "", "family": "openai",
            "auth": AU.HARNESS_LOGIN, "full_access": True, "price_in": 0.0, "price_out": 0.0}  # fmt: skip
    return tpl(**{**base, **kw})


def consented(t: T.Template):
    """The folded state: the template approved and the codex login pass-through consented."""
    log = Log()
    log.task("X-1", "src/a/*.py")
    log.add("approval.granted", t.subject, "op", T0, digest=t.digest(), human=True,
            user="op", host="h", token_hash="", note="")  # fmt: skip
    log.add("approval.granted", AU.subject("codex"), "op", T0, digest=AU.digest("codex", FILES),
            human=True, user="op", host="h", token_hash="", note="")  # fmt: skip
    return fold(list(log.events), strict=False)


def fake_codex(tmp_path) -> OC.Binary:
    """The fake of the descriptor test, recording into its CODEX_HOME: a confined lane can write
    nowhere else a test can predict."""
    d = tmp_path / "cbin"
    d.mkdir(exist_ok=True)
    p = d / "codex"
    text = FAKE.replace('open({rec!r}, "w")', 'open(os.path.join(home, "crecord.json"), "w")')
    p.write_text(text.format(py=sys.executable))
    p.chmod(0o755)
    return OC.Binary("codex", str(p), "0.172.0", True)


def launch(tmp_path, tree, t=None, **kw):
    t = t or cx()
    args = {"t": t, "binary": fake_codex(tmp_path), "state": consented(t), **kw}
    req = request(tmp_path, tree, **args)
    req.cfg.lanes.auth = {"codex": FILES}
    return LN.launch(req)


def seen(tmp_path, r) -> dict:
    list(r.driver.events(r.handle, idle_s=30))
    record = Path(r.prep.home) / PR.PRIVATE_DIR / "home" / "crecord.json"
    return json.loads(record.read_text())


def stop(r, repo, home) -> None:
    r.driver.stop(r.handle)
    r.release()
    PR.resolve("codex", repo).cleanup(home)


def test_full_access_is_off_by_default_and_in_the_approved_digest():
    off, on = cx(full_access=False), cx()
    assert (
        "full_access" not in off.body() and T.Template("a", "codex", "r", "f").full_access is False
    )
    assert "full_access = true" in on.body() and on.digest() != off.digest()


def test_full_access_is_refused_for_a_harness_that_cannot_do_it(tree):
    repo, _wt, _home = tree
    bad = T.problems(tpl(harness="claude", full_access=True), root=repo)
    assert any("full_access is not supported" in b for b in bad), bad


def test_without_full_access_the_lane_keeps_the_workspace_sandbox(tmp_path, tree, real_home):
    repo, _wt, home = tree
    r = launch(tmp_path, tree, cx(full_access=False))
    assert isinstance(r, LN.Launched), r
    a = seen(tmp_path, r)["argv"]
    assert a[a.index("--sandbox") + 1] == "workspace-write"
    assert "sandbox is OFF" not in r.decision_note
    stop(r, repo, home)


@confined
def test_a_full_access_lane_runs_in_its_worktree_and_says_so(tmp_path, tree, real_home):
    repo, _wt, home = tree
    r = launch(tmp_path, tree)
    assert isinstance(r, LN.Launched), r
    got = seen(tmp_path, r)
    a = got["argv"]
    assert a[a.index("--sandbox") + 1] == FULL
    assert 'approval_policy="never"' in a
    assert "sandbox is OFF" in r.decision_note
    stop(r, repo, home)


def test_full_access_outside_a_linked_worktree_starts_nothing(tmp_path, tree, real_home):
    repo, _wt, home = tree
    r = launch(tmp_path, (repo, repo, home))  # the primary checkout is no linked worktree
    assert isinstance(r, LN.Refused), r
    assert "worktree" in " ".join(r.reasons)
    assert not list(tmp_path.rglob("crecord.json"))


def test_full_access_needs_a_named_worktree_never_the_current_directory(
    tmp_path, tree, real_home, monkeypatch
):
    repo, wt, home = tree
    monkeypatch.chdir(wt)  # an empty path would resolve here, a linked worktree
    r = launch(tmp_path, (repo, Path(""), home))
    assert isinstance(r, LN.Refused), r
    assert "absolute" in " ".join(r.reasons), r.reasons


def test_full_access_never_starts_without_the_blocking_hook(tmp_path, tree, real_home, monkeypatch):
    weak = LH.Strength("codex", LH.DETECT, "git-pre-commit", "", "no lane hook door")
    monkeypatch.setattr(LH, "strength", lambda harness, **_: weak)  # detection at commit only
    r = launch(tmp_path, tree)
    assert isinstance(r, LN.Refused) and "blocking hook" in " ".join(r.reasons), r
    assert not list(tmp_path.rglob("crecord.json"))


@pytest.mark.parametrize(
    "key", ["command", "args", "env", "tool_timeout_sec", "default_tools_approval_mode"]
)
def test_server_settings_may_not_name_ddflows_own_keys(tmp_path, key):
    """Neither replaced nor silently dropped: the launch says which key to remove."""
    mcp = replace(HR.get("codex").mcp, server_settings={key: "x"})
    req = SimpleNamespace(repo=tmp_path, agent="lane-7", worktree=tmp_path)
    with pytest.raises(HC.HomeConfigError, match=rf"server_settings.*{key}"):
        PR._home_config(req, mcp, tmp_path / "home")


@pytest.mark.parametrize("extra", ['user_home = "~/.x"', 'server_settings = { required = "true" }'])
def test_a_home_config_knob_without_a_home_config_is_refused_at_load(extra):
    text = (
        'id = "x"\nrank = 99\nfamily = "x"\ntitle = "X"\ndelta = "x.md"\n\n'
        f'[mcp]\npath = ".mcp.json"\nshape = "mcpServers"\n{extra}\n\n'
        '[verified]\ndate = "2026-12-23"\nsources = ["test"]\n'
    )
    with pytest.raises(DescriptorError, match="config_file"):
        HR.parse(text, "x")


def test_a_sandboxed_lane_waits_for_ddflows_server(tmp_path, tree, real_home):
    repo, _wt, home = tree
    r = launch(tmp_path, tree, cx(full_access=False))
    assert isinstance(r, LN.Launched), r
    config = TOML.DEFAULT.loads(seen(tmp_path, r)["config"])
    # without it the first turn starts before the server is up and finds no ddflow tool
    assert config["mcp_servers"]["ddflow"]["required"] is True
    stop(r, repo, home)


@confined
def test_the_login_copy_is_where_the_redirected_codex_home_reads_it(tmp_path, tree, real_home):
    repo, _wt, home = tree
    r = launch(tmp_path, tree)
    assert isinstance(r, LN.Launched), r
    got = seen(tmp_path, r)
    copy = Path(got["codex_home"]) / "auth.json"
    assert copy.read_text() == LOGIN and (copy.stat().st_mode & 0o777) == 0o400
    stop(r, repo, home)
    assert not copy.exists()
    assert (real_home / ".codex" / "auth.json").read_text() == LOGIN


# --- the lane's blocking hook ------------------------------------------------------------------
# Payload shapes recorded from codex-cli 0.172.0 against a canned local endpoint (2026-12-23):
# docs/ddflow/codex-lane.md.

BASH = {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": "ls"}}
PATCH = "*** Begin Patch\n*** Add File: secret/x.txt\n+hello\n*** End Patch\n"
APPLY = {"hook_event_name": "PreToolUse", "tool_name": "apply_patch",
         "tool_input": {"command": PATCH}}  # fmt: skip


def test_a_codex_apply_patch_call_names_the_files_it_writes():
    """B-codex-apply-patch-unjudged: without paths the lease check lets the write through."""
    assert CK.paths_of(APPLY) == ["secret/x.txt"]
    assert CK.paths_of(BASH) == []


@confined
def test_a_codex_lane_has_a_blocking_hook_in_its_codex_home(tmp_path, tree, real_home):
    repo, wt, home = tree
    r = launch(tmp_path, tree)
    assert isinstance(r, LN.Launched), r
    got = seen(tmp_path, r)
    assert "--dangerously-bypass-hook-trust" in got["argv"]  # without it codex skips the hook
    doc = json.loads((Path(got["codex_home"]) / "hooks.json").read_text())
    entry = doc["hooks"]["PreToolUse"][0]
    config = TOML.DEFAULT.loads((Path(got["codex_home"]) / "config.toml").read_text())
    assert "mcp_servers" not in config  # edit-only: nothing in the lane can record in ddflow
    for tool in ("Bash", "apply_patch", "request_user_input"):
        assert re.search(entry["matcher"], tool), tool
    assert r.prep.level == "prevent"
    argv = shlex.split(entry["hooks"][0]["command"])

    def run(payload) -> int:
        body = json.dumps({**payload, "cwd": str(wt)})
        return subprocess.run(
            argv, input=body, capture_output=True, text=True, cwd=wt, timeout=120
        ).returncode

    assert run({**BASH, "tool_input": {"command": "git stash"}}) == 2
    probe = PATCH.replace("secret", CK.PROBE_DIR)  # the path every lane hook refuses
    assert run({**APPLY, "tool_input": {"command": probe}}) == 2
    assert run(BASH) == 0
    stop(r, repo, home)
    assert not (Path(got["codex_home"]) / "hooks.json").exists()
