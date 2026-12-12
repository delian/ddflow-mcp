"""The pre_tool hook door enforces lease globs for file writes (B20429bf39a).

`ddflow hooks run pre_tool` used to check only forbidden Bash commands: a tool call that
wrote a file slipped through without a lease-glob check, and plugin-style harnesses (kilo,
opencode) had no plan, so `ddflow hooks run pre_tool --harness kilo` reached no entry point at
all. The project door now reuses the lane's lease check (`lanehooks_check.verdict`) and
`plan_for` resolves plugin harnesses too.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from conftest import run_cli
from test_hook_lapsed_lease import _setup

from ddflow.api import setup as AS
from ddflow.infra import worktree as W
from ddflow.infra.log import EventLog, default_agent_id
from ddflow.services import hookio
from ddflow.services import leases as L
from ddflow.services.swarm import lanehooks_check as CK


def test_plugin_harnesses_have_a_hook_entry_point():
    for hid in ("kilo", "opencode"):
        plan = hookio.plan_for(hid)
        assert plan is not None, hid
        assert plan.normalizer and plan.emitter, hid


def _refuse_lane(repo, agent):
    return (["src/a.py"], ["CHANGELOG.md"])


def test_pre_tool_refuses_a_write_outside_the_lease(repo, monkeypatch):
    monkeypatch.setattr(CK, "_mine", _refuse_lane)
    out = AS.hooks(
        repo,
        action="run",
        event="pre_tool",
        harness="claude",
        agent="lane-1",
        stdin=json.dumps(
            {"tool_name": "Edit", "tool_input": {"file_path": "src/b.py"}, "cwd": str(repo)}
        ),
    )
    assert out.data["result"] == "denied"
    assert "outside the item's lease globs" in out.data["stdout"]


def test_pre_tool_allows_a_write_inside_the_lease(repo, monkeypatch):
    monkeypatch.setattr(CK, "_mine", _refuse_lane)
    out = AS.hooks(
        repo,
        action="run",
        event="pre_tool",
        harness="claude",
        agent="lane-1",
        stdin=json.dumps(
            {"tool_name": "Write", "tool_input": {"file_path": "src/a.py"}, "cwd": str(repo)}
        ),
    )
    assert out.data["result"] == "allowed"
    assert out.data["stdout"] == ""


def test_pre_tool_roots_the_lease_at_the_repo_not_the_tool_cwd(repo, monkeypatch):
    """A write inside the lease, made from a SUBDIRECTORY cwd, must be judged against the
    repo root (where `_mine` roots the lease globs). With `root=None` it is misresolved
    against the subdir and wrongly refused."""
    sub = repo / "sub"
    monkeypatch.setattr(CK, "_mine", lambda repo, agent: (["sub/**"], []))
    out = AS.hooks(
        repo,
        action="run",
        event="pre_tool",
        harness="claude",
        agent="lane-1",
        stdin=json.dumps(
            {
                "tool_name": "Write",
                "tool_input": {"file_path": str(sub / "file.py")},
                "cwd": str(sub),
            }
        ),
    )
    assert out.data["result"] == "allowed"
    assert out.data["stdout"] == ""


def test_pre_tool_refuses_a_write_when_the_agent_holds_no_lease(repo, monkeypatch):
    """An agent holding no live lease must not write any file: the same refusal the lane
    check gives, now that the project door reuses it (a no-lease write is outside every
    lease the agent holds)."""
    monkeypatch.setattr(CK, "_mine", lambda repo, agent: ([], []))
    out = AS.hooks(
        repo,
        action="run",
        event="pre_tool",
        harness="claude",
        agent="lane-1",
        stdin=json.dumps(
            {"tool_name": "Edit", "tool_input": {"file_path": "src/b.py"}, "cwd": str(repo)}
        ),
    )
    assert out.data["result"] == "denied"
    assert "no live lease" in out.data["stdout"]


def _project_write(repo: Path, tree: Path, agent: str = "", cwd: Path | None = None) -> dict:
    return AS.hooks(
        repo,
        action="run",
        event="pre_tool",
        harness="kilo",
        agent=agent,
        stdin=json.dumps(
            {
                "session_id": "claimed-session",
                "tool_name": "edit",
                "tool_input": {"filePath": str(tree / "src" / "a.py")},
                "cwd": str(cwd or tree),
            }
        ),
    ).data


@pytest.mark.parametrize("ambient", ["claimed-lane", "", None])
def test_project_hook_recovers_the_claimed_lane_without_an_agent_argument(
    repo, cfg, monkeypatch, ambient
):
    """Bc6cdcb037e: only the payload cwd, never the plugin host's cwd or shell, names the tree."""
    tree = _setup(repo, cfg, holder="claimed-lane")
    monkeypatch.chdir(repo)
    if ambient is not None:
        monkeypatch.setenv("DDFLOW_AGENT", ambient)
    else:
        monkeypatch.delenv("DDFLOW_AGENT", raising=False)

    out = _project_write(repo, tree)

    assert out["result"] == "allowed", out["note"]


def test_project_hook_does_not_confuse_an_explicit_name_with_a_derived_one(repo, cfg, monkeypatch):
    """An explicit string that equals the default is not the resolver's derived provenance."""
    tree = _setup(repo, cfg, holder="claimed-lane")
    monkeypatch.chdir(repo)
    monkeypatch.delenv("DDFLOW_AGENT", raising=False)
    explicit = default_agent_id(repo)

    out = _project_write(repo, tree, explicit)

    assert out["result"] == "denied"
    assert f"lane {explicit} holds no live lease" in out["note"]


def test_project_hook_recovers_the_claimed_lane_from_a_nested_tool_cwd(repo, cfg, monkeypatch):
    tree = _setup(repo, cfg, holder="claimed-lane")
    monkeypatch.chdir(repo)
    monkeypatch.delenv("DDFLOW_AGENT", raising=False)

    out = _project_write(repo, tree, cwd=tree / "src")

    assert out["result"] == "allowed", out["note"]


def test_project_hook_keeps_a_wrong_ambient_lane_refused(repo, cfg, monkeypatch):
    tree = _setup(repo, cfg, holder="claimed-lane")
    monkeypatch.chdir(repo)  # the host's cwd differs from the tool call's claimed cwd
    monkeypatch.setenv("DDFLOW_AGENT", "wrong-lane")

    out = _project_write(repo, tree)

    assert out["result"] == "denied"
    assert "lane wrong-lane holds no live lease" in out["note"]
    assert AS.refusal_exit("kilo", out) == 2


def _claim_other_tree(repo: Path, cfg, holder: str) -> Path:
    assert run_cli(repo, "task", "add", "T2", "--title", "other", "--globs", "other/*")[0] == 0
    other = W.create(repo, cfg, "T2")
    L.acquire(
        EventLog(repo, holder),
        cfg,
        "T2",
        holder=holder,
        worktree=W.store_path(repo, other.path),
        branch=other.branch,
        globs=["other/*"],
    )
    return other.path


def test_project_hook_refuses_a_live_ambient_lane_in_another_lanes_tree(repo, cfg, monkeypatch):
    claimed = _setup(repo, cfg, holder="claimed-lane")
    _claim_other_tree(repo, cfg, "other-live")
    monkeypatch.chdir(repo)
    monkeypatch.setenv("DDFLOW_AGENT", "other-live")

    out = _project_write(repo, claimed)

    assert out["result"] == "denied"
    assert "lane other-live" in out["note"]


def test_project_hook_refuses_a_live_default_named_lane_in_another_tree(repo, cfg, monkeypatch):
    claimed = _setup(repo, cfg, holder="claimed-lane")
    default_name = default_agent_id(repo)
    _claim_other_tree(repo, cfg, default_name)
    monkeypatch.chdir(repo)
    monkeypatch.setenv("DDFLOW_AGENT", default_name)

    out = _project_write(repo, claimed)

    assert out["result"] == "denied"
    assert f"lane {default_name}" in out["note"]


def test_project_hook_keeps_an_unclaimed_tree_refused(repo, cfg, monkeypatch):
    claimed = _setup(repo, cfg, holder="claimed-lane")
    unclaimed = claimed.parent / "unclaimed"
    unclaimed.mkdir()
    monkeypatch.chdir(unclaimed)
    monkeypatch.delenv("DDFLOW_AGENT", raising=False)

    out = _project_write(repo, claimed, cwd=unclaimed)

    assert out["result"] == "denied"
    assert "holds no live lease: stop; do not write any file" in out["note"]
    assert AS.refusal_exit("kilo", out) == 2
