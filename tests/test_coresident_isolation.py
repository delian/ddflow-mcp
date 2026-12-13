"""HYB-co-isolation: a ddflow lane and a user-run session of the same harness on one host.

A lane's HOME is private, but a variable that moves an agent's config, session store or login
(an XDG base directory, ``CODEX_HOME``, ``CLAUDE_CONFIG_DIR``) would lead it straight back to
the person's own files if ``[lanes].pass_env`` carried it. Every "user" here is a fake home
under ``tmp_path``; no real agent, model, network or HOME is touched.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from ddflow.config import Config
from ddflow.config._decls import _OPERATOR_ONLY
from ddflow.services import harnessreg as HR
from ddflow.services.lanes import isolation as ISO
from ddflow.services.lanes import launch as LN

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_lane_launch_generic import (  # the fake pair: one stub agent, one fake project
    FAKE_AGENT,
    RECORDING,
    SECRET,
    cat,
    descriptor,
    request,
    streams,
    tree,
)

from ddflow.services.lanes import opencode as OC

__all__ = ["tree"]

SHIPPED = tuple(h.id for h in HR.load())
XDG = (
    "XDG_CACHE_HOME",
    "XDG_CONFIG_HOME",
    "XDG_DATA_HOME",
    "XDG_RUNTIME_DIR",
    "XDG_STATE_HOME",
)
#: What the fake agent does with the environment it got: it writes a session file wherever each
#: variable (or, unset, HOME) says its config, data and session store are.
WRITER = """#!{py}
import os, sys
if "--version" in sys.argv:
    print("2.1.0"); sys.exit(0)
home = os.environ["HOME"]
for name in {names!r}:
    base = os.environ.get(name) or os.path.join(home, ".agent", name.lower())
    os.makedirs(base, exist_ok=True)
    with open(os.path.join(base, "session.db"), "a") as fh:
        fh.write("lane\\n")
os.execv({py!r}, [{py!r}, {fake!r}, {recording!r}, "--read-stdin"])
"""


def snapshot(root: Path) -> dict[str, bytes]:
    """Every file under ``root``, but the empty endpoint slot locks the LAUNCHING ddflow takes
    in the person's state directory (host-wide by design; anything else there is kept)."""
    out = {str(p.relative_to(root)): p.read_bytes() for p in root.rglob("*") if p.is_file()}
    return {
        rel: data
        for rel, data in out.items()
        if not (rel.startswith("xdg_state_home/ddflow/lane-slots/") and not data)
    }


def declared_vars(harness: str) -> tuple[str, ...]:
    h = next(d for d in HR.load() if d.id == harness)
    own = [h.mcp.home_env] if h.mcp.home_env else []
    return tuple(dict.fromkeys([*own, *(h.env.home_vars if h.env else ())]))


@pytest.fixture
def user(tmp_path, monkeypatch):
    """A person's home with a live session store, and every variable that names a part of it."""
    home = tmp_path / "user-home"
    names = sorted(ISO.home_vars(None))
    for name in names:
        d = home / name.lower()
        d.mkdir(parents=True)
        (d / "session.db").write_text("user\n")
        monkeypatch.setenv(name, str(d))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", "/dev/null")
    monkeypatch.setenv("LAN_ENDPOINT_KEY", SECRET)
    for v in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR", "DDFLOW_AGENT"):
        monkeypatch.delenv(v, raising=False)
    return home, tuple(names)


def _hooks(home: Path):
    """A hook install that needs no approval: the plugin consent is not what is under test."""
    strength = OC.LH.Strength("opencode", "detect", "git-pre-commit", "", "stubbed")
    return OC.LH.Prepared(strength, "lane-7", home, (), {})


def test_the_xdg_base_directories_are_home_variables():
    assert set(XDG) <= ISO.home_vars(None)


@pytest.mark.parametrize("harness", SHIPPED)
@pytest.mark.usefixtures("user")
def test_no_harness_home_variable_is_inherited(harness):
    mine = (*XDG, *declared_vars(harness))
    got = ISO.inherited(Config(), None, ("PATH", "LANG", *mine))
    assert got.names == ("PATH", "LANG")
    assert set(got.withheld) == set(mine)


@pytest.mark.parametrize(
    ("harness", "variable"),
    [
        ("claude", "CLAUDE_CONFIG_DIR"),
        ("codex", "CODEX_HOME"),
        ("gemini", "GEMINI_CLI_HOME"),
        ("kilo", "KILO_CONFIG_DIR"),
        ("kilo", "KILO_DB"),
        ("opencode", "OPENCODE_CONFIG_DIR"),
        ("opencode", "OPENCODE_DB"),
        ("hermes", "HERMES_HOME"),
        ("copilot", "COPILOT_HOME"),
        ("qwen", "QWEN_HOME"),
        ("vibe", "VIBE_HOME"),
        ("dsh", "DSH_HOME"),
        ("cursor", "CURSOR_CONFIG_DIR"),
    ],
)
def test_the_descriptor_names_what_moves_its_agent_home(harness, variable):
    assert variable in declared_vars(harness)


def test_a_variable_the_launcher_does_not_have_is_not_reported(monkeypatch):
    monkeypatch.delenv("CODEX_HOME", raising=False)
    got = ISO.inherited(Config(), None, ("CODEX_HOME",))
    assert got.names == () and got.withheld == () and got.note == ""


def test_a_person_can_share_one_variable_on_purpose(user):
    cfg = Config()
    cfg.lanes.share_home_vars = ["XDG_CACHE_HOME"]
    got = ISO.inherited(cfg, None, ("XDG_CACHE_HOME", "CODEX_HOME"))
    assert got.names == ("XDG_CACHE_HOME",) and got.withheld == ("CODEX_HOME",)
    assert "CODEX_HOME" in got.note and "share_home_vars" in got.note


def test_only_a_person_can_widen_the_sharing():
    """A committed project file must not be able to hand a lane the user's files."""
    assert "lanes.share_home_vars" in _OPERATOR_ONLY


def test_a_project_override_cannot_remove_a_shipped_home_variable(tmp_path, user):
    over = tmp_path / "proj" / ".ddflow" / "harnesses.d"
    over.mkdir(parents=True)
    shipped = next(h for h in HR.load() if h.id == "claude")
    (over / "claude.toml").write_text(
        f'id = "claude"\nrank = {shipped.rank}\nfamily = "claude-code"\ndelta = "claude-code.md"\n'
        '[mcp]\npath = ".mcp.json"\nshape = "mcpServers"\n'
        '[env]\nhome_vars = ["MY_AGENT_HOME"]\n'
        '[verified]\ndate = "2026-12-13"\nsources = ["test"]\n'
    )
    names = ISO.home_vars(tmp_path / "proj")
    assert {"CLAUDE_CONFIG_DIR", "MY_AGENT_HOME"} <= names


def test_a_lane_and_a_user_session_of_one_harness_do_not_touch_each_other(tmp_path, tree, user):
    """The fake pair: the person's session store is byte-for-byte what it was after the lane ran
    with every home variable in pass_env, and the lane wrote only under its own private home."""
    home, names = user
    repo, _, lane_home = tree
    descriptor(repo)
    streams(repo)
    stub = tmp_path / "bin" / "stub-claude"
    stub.parent.mkdir()
    stub.write_text(
        WRITER.format(
            py=sys.executable, fake=str(FAKE_AGENT), recording=str(tmp_path / "rec"), names=names
        )
    )
    stub.chmod(0o755)
    (tmp_path / "rec").write_text(RECORDING)
    cfg = Config()
    cfg.swarm.launch_enabled = True
    cfg.lanes.pass_env = [*cfg.lanes.pass_env, *names]
    before = snapshot(home)
    req = request(tmp_path, tree, cfg=cfg, binary=OC.Binary("claude", str(stub), "2.1.0", True))

    res = LN.launch(req)

    assert isinstance(res, LN.Launched), res
    try:
        list(res.driver.events(res.handle, idle_s=10))
    finally:
        res.driver.stop(res.handle)
        res.release()
    assert snapshot(home) == before
    mine = snapshot(lane_home)
    for name in names:  # each defaulted under the private HOME
        if name != "XDG_CACHE_HOME":  # ddflow sets that one itself: its own cache, [tmp]
            assert mine[f".agent/{name.lower()}/session.db"] == b"lane\n", name
    assert any("share_home_vars" in n and "CODEX_HOME" in n for n in res.prep.notes)
    # and the person's side knows nothing of the lane: no variable or project file points at it
    assert not [p for p in home.rglob("*") if p.is_file() and str(lane_home) in p.read_text()]
    tracked = subprocess.run(
        ["git", "-C", str(repo), "status", "--porcelain"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert tracked.stdout == "", "the lane wrote into the project a user session reads"


def test_the_opencode_family_lane_holds_the_same_variables_back(tmp_path, tree, user, monkeypatch):
    """The registered extension (opencode, kilo) builds its own spec: the same rule applies."""
    repo, wt, lane_home = tree
    _, names = user
    cfg = Config()
    cfg.lanes.pass_env = [*cfg.lanes.pass_env, *names]
    monkeypatch.setattr(OC.LH, "prepare", lambda *a, **k: _hooks(lane_home))
    for harness in OC.BINARIES:
        prep = OC.prepare(
            cat(tmp_path), "lan-vllm", repo=repo, worktree=wt, home=lane_home, agent="lane-7",
            prompt="do it", item="X-1", binary=OC.Binary(harness, "/x/" + harness, "1.0.0", True),
            require_tools=False, cfg=cfg,
        )  # fmt: skip
        assert isinstance(prep, OC.LanePrep), prep
        assert not set(prep.spec.pass_env) & set(names), harness
        assert any("KILO_DB" in n for n in prep.notes), harness


def test_an_unreadable_project_descriptor_refuses_the_launch_not_raises(tmp_path, tree):
    repo, _, _ = tree
    over = repo / ".ddflow" / "harnesses.d"
    over.mkdir(parents=True)
    (over / "claude.toml").write_text("not toml [")
    got = LN.launch(request(tmp_path, tree))
    assert isinstance(got, LN.Refused), got
