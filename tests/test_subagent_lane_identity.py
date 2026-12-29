"""B-subagent-lane-uses-control-identity: a lane standing in its own worktree acts as itself.

A subagent lane that claims under its own name and then runs ddflow from its worktree without
naming itself again must not fall to the tree-derived default (`host-<item>-<hash>`): that name
holds claims nobody made, collides with the control session's, and leaves `ddflow lanes` with
rows no lane owns. The caller's directory inside a live lease's worktree names the holder.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from _cli_helpers import run_cli

from ddflow.config import Config
from ddflow.core import continuation as C
from ddflow.core.model import fold
from ddflow.infra import log as L
from ddflow.infra.log import EventLog
from ddflow.services import identity as ID


def _claim(repo: Path, item: str, lane: str) -> Path:
    code, out, err = run_cli(repo, "claim", item, agent=lane)
    assert code == 0, out + err
    return repo / ".ddflow" / "worktrees" / item


def _unnamed(repo: Path, cwd: Path, *argv: str) -> tuple[int, str, str]:
    """ddflow as a harness shell runs it: standing in ``cwd``, no --agent, no DDFLOW_AGENT."""
    env = {k: v for k, v in os.environ.items() if k != "DDFLOW_AGENT"}
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1])
    p = subprocess.run(
        [sys.executable, "-m", "ddflow", "--repo", str(repo), *argv],
        capture_output=True, text=True, cwd=cwd, env=env, timeout=300,
    )  # fmt: skip
    return p.returncode, p.stdout, p.stderr


@pytest.fixture
def proj(repo, monkeypatch):
    monkeypatch.delenv("DDFLOW_AGENT", raising=False)
    monkeypatch.setenv("CLAUDECODE", "1")
    L._AGENT_ID_CACHE.clear()
    assert run_cli(repo, "init")[0] == 0
    for item in ("L-1", "L-2", "L-3", "L-4"):
        code, out, err = run_cli(repo, "task", "add", item, "--title", item, "--globs", f"{item}/*")
        assert code == 0, out + err
    return repo


def test_an_unnamed_caller_in_a_lane_worktree_resolves_to_the_lease_holder(proj, monkeypatch):
    tree = _claim(proj, "L-1", "lane-a")
    monkeypatch.chdir(tree)
    who = ID.resolve(proj, Config.load(proj))
    assert who.id == "lane-a" and who.source == "tree", who


def test_the_control_checkout_still_derives_its_own_name(proj, monkeypatch):
    _claim(proj, "L-1", "lane-a")
    monkeypatch.chdir(proj)
    who = ID.resolve(proj, Config.load(proj))
    assert who.source == "derived", who


def test_a_subdirectory_of_the_lane_worktree_counts_as_the_worktree(proj, monkeypatch):
    tree = _claim(proj, "L-1", "lane-a")
    (tree / "sub").mkdir()
    monkeypatch.chdir(tree / "sub")
    assert ID.resolve(proj, Config.load(proj)).id == "lane-a"


def test_a_named_caller_in_a_lane_worktree_keeps_its_own_name(proj, monkeypatch):
    tree = _claim(proj, "L-1", "lane-a")
    monkeypatch.chdir(tree)
    assert ID.resolve(proj, Config.load(proj), "lane-z") == ("lane-z", "explicit")


def test_two_lanes_sharing_a_session_claim_under_their_own_names(proj):
    tree_a = _claim(proj, "L-1", "lane-a")
    tree_b = _claim(proj, "L-2", "lane-b")
    for tree, item in ((tree_a, "L-3"), (tree_b, "L-4")):
        code, out, err = _unnamed(proj, tree, "claim", item, "--no-worktree")
        assert code == 0, out + err
    # the rows, not the text: the report says more under its table than who the lanes are
    code, out, err = run_cli(proj, "lanes", "--json")
    assert code == 0, out + err
    holders = {ln["name"] for ln in json.loads(out)["lanes"]}
    assert holders == {"lane-a", "lane-b"}, out


def test_a_lease_less_tree_keeps_the_derived_name(proj, monkeypatch):
    tree = _claim(proj, "L-1", "lane-a")
    code, out, err = run_cli(proj, "release", "L-1", "--note", "t", agent="lane-a")
    assert code == 0, out + err
    monkeypatch.chdir(tree)
    assert ID.resolve(proj, Config.load(proj)).source == "derived"


# -- the Stop-hook offer names the lane ------------------------------------------------------


def test_the_offer_to_a_named_lane_carries_its_name():
    d = C.decide(C.Inputs(mode="auto", ready=("X-1",), lane="lane-c"))
    assert "ddflow --agent lane-c claim X-1" in d.prompt, d.prompt
    assert "`ddflow --agent lane-c next`" in d.prompt, d.prompt
    held = C.decide(C.Inputs(mode="auto", held=("H-1",), lane="lane-c"))
    assert "ddflow --agent lane-c gate status H-1" in held.prompt, held.prompt


def test_the_offer_to_an_unnamed_caller_is_unchanged():
    d = C.decide(C.Inputs(mode="auto", ready=("X-1",)))
    assert "`ddflow claim X-1`" in d.prompt and "--agent" not in d.prompt


def test_a_lease_on_an_enclosing_tree_does_not_hide_the_lane_inside_it(proj, monkeypatch):
    """Worktrees live under the checkout, so a lease bound to the primary checkout contains
    every lane's tree: the MOST SPECIFIC tree names the caller, not the enclosing one."""
    lane_tree = _claim(proj, "L-1", "lane-a")
    _claim(proj, "L-3", "ctl")
    real = ID.W.load_path

    def load_path(repo, stored):  # ctl's lease is bound to the primary checkout itself
        return Path(repo) if stored.rstrip("/").endswith("L-3") else real(repo, stored)

    monkeypatch.setattr(ID.W, "load_path", load_path)
    monkeypatch.chdir(lane_tree)
    assert ID.resolve(proj, Config.load(proj)).id == "lane-a"
    monkeypatch.chdir(proj)
    assert ID.resolve(proj, Config.load(proj)).id == "ctl"


def test_a_lane_with_no_lease_is_not_taken_for_the_control_lease_around_it(proj, monkeypatch):
    """The control session's lease on the primary checkout encloses every lane worktree under
    it; a lane that has not claimed anything yet is still no control session."""
    lane_tree = _claim(proj, "L-1", "lane-a")
    assert run_cli(proj, "release", "L-1", "--note", "t", agent="lane-a")[0] == 0
    _claim(proj, "L-3", "ctl")
    real = ID.W.load_path

    def load_path(repo, stored):  # ctl's lease is bound to the primary checkout itself
        return Path(repo) if stored.rstrip("/").endswith("L-3") else real(repo, stored)

    monkeypatch.setattr(ID.W, "load_path", load_path)
    monkeypatch.chdir(lane_tree)
    assert ID.resolve(proj, Config.load(proj)).source == "derived"
    monkeypatch.chdir(proj)
    assert ID.resolve(proj, Config.load(proj)).id == "ctl"


def test_a_deeper_root_that_does_not_hold_the_caller_does_not_outrank_its_own_tree(
    proj, monkeypatch
):
    """ "Most specific" is among the trees the caller stands IN, never absolute path depth: the
    tree the root names is only the fallback when the directory is in none of them."""
    _claim(proj, "L-1", "lane-a")
    _claim(proj, "L-3", "ctl")
    lane_dir = proj.parent / "l"
    lane_dir.mkdir()
    deep_root = proj / "a" / "b" / "c" / "d"
    real = ID.W.load_path

    def load_path(repo, stored):
        if stored.rstrip("/").endswith("L-1"):
            return lane_dir
        return deep_root if stored.rstrip("/").endswith("L-3") else real(repo, stored)

    monkeypatch.setattr(ID.W, "load_path", load_path)
    monkeypatch.chdir(lane_dir)
    assert ID.resolve(deep_root, Config.load(proj)).id == "lane-a"


def test_the_offer_quotes_a_lane_name_for_the_shell():
    d = C.decide(C.Inputs(mode="auto", ready=("X-1",), lane="lane one"))
    assert "ddflow --agent 'lane one' claim X-1" in d.prompt, d.prompt


def test_checkout_root_reads_the_dot_git_entries_without_running_git(tmp_path, monkeypatch):
    """The nearest directory at or above the path with a `.git` entry: the primary's directory,
    or a linked worktree's pointer file. Git itself is never asked."""
    from ddflow.infra import git as G
    from ddflow.infra import paths as PATHS

    def no_git(*a, **kw):
        raise AssertionError("checkout_root must not run git")

    monkeypatch.setattr(G, "run", no_git)
    primary = tmp_path / "primary"
    (primary / ".git").mkdir(parents=True)
    lane = primary / ".ddflow" / "worktrees" / "L-1"
    (lane / "sub").mkdir(parents=True)
    (lane / ".git").write_text("gitdir: ../../../.git/worktrees/L-1\n")
    assert PATHS.checkout_root(lane / "sub") == lane
    assert PATHS.checkout_root(lane) == lane
    assert PATHS.checkout_root(primary / "src") == primary
    assert PATHS.checkout_root(Path("/")) is None  # (tmp_path may itself sit inside a checkout)


@pytest.mark.parametrize("verb", ["stop", "pause", "release"])
def test_a_verb_that_ends_a_hold_never_acts_as_the_lane_from_its_tree(proj, verb):
    """B900f0b671b: a reviewer or hook standing in the lane's tree under no name is not the lane
    when it ends something; it holds nothing and the live claim is left alone."""
    tree = _claim(proj, "L-1", "lane-a")
    words = {
        "stop": ["stop"],
        "pause": ["pause", "L-1", "--note", "t"],
        "release": ["release", "L-1", "--note", "t"],
    }[verb]
    code, out, err = _unnamed(proj, tree, *words)
    assert code != 0, (verb, code, out + err)  # it ran as nobody who holds L-1
    assert "paused L-1" not in out + err and "released L-1" not in out + err, out + err
    it = fold(EventLog(proj).read_all(), strict=False).items["L-1"]
    assert it.lease is not None and it.lease.holder == "lane-a", it.lease
    assert not it.paused


def test_the_tree_rule_setting_does_not_leak_to_the_next_in_process_command(
    proj, monkeypatch, request
):
    """Two real `Ctx` objects in one process, the way an in-process runner builds them: a `stop`
    turns the lane-tree rule off for itself, and the next command still gets it."""
    from ddflow.surfaces.cli import build_parser
    from ddflow.surfaces.context import Ctx

    request.addfinalizer(lambda: ID.allow_tree_identity(True))  # the flag is process-wide state
    tree = _claim(proj, "L-1", "lane-a")
    monkeypatch.chdir(tree)

    def ctx_for(*words: str) -> Ctx:
        return Ctx(build_parser().parse_args(["--repo", str(proj), *words]))

    ending = ctx_for("stop")
    assert ending.identity.source == "derived", ending.identity
    nxt = ctx_for("status")
    assert (nxt.identity.id, nxt.identity.source) == ("lane-a", "tree"), nxt.identity
    again = ctx_for("pause", "L-1", "--note", "t")
    assert again.identity.source == "derived", again.identity
