"""A primary checkout of ddflow's own code and a lane's worktree of it, in a temporary folder,
and a way to run code with the lane's ddflow imported (tests/test_lane_code_isolation*.py)."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

LANE = "lane-a"
#: Runs statements after the lane's ddflow was imported, and says what stopped them.
RUN = """
import os, shutil, sqlite3, subprocess, sys
from pathlib import Path
sys.path.insert(0, {tree!r})
import ddflow
P, T, L = Path({primary!r}), Path({tree!r}), Path({lane!r})
try:
    {code}
    print("done")
except (OSError, sqlite3.Error) as exc:
    print(type(exc).__name__, exc)
"""


def _git(cwd: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-C", str(cwd), *args], capture_output=True, text=True, check=True
    )
    return done.stdout.strip()


@pytest.fixture(scope="module")
def made(tmp_path_factory) -> tuple[Path, Path]:
    """(the primary checkout, a lane's worktree of it), both holding this tree's ddflow."""
    primary = tmp_path_factory.mktemp("own") / "proj"
    keep = shutil.ignore_patterns("__pycache__")
    shutil.copytree(ROOT / "ddflow", primary / "ddflow", ignore=keep)
    (primary / ".gitignore").write_text("__pycache__/\n.ddflow/local/\n.ddflow/worktrees/\n")
    subprocess.run(["git", "init", "-q", "-b", "main", str(primary)], check=True)
    _git(primary, "config", "user.email", "t@localhost")
    _git(primary, "config", "user.name", "t")
    _git(primary, "add", "-A")
    _git(primary, "commit", "-qm", "one")
    tree = primary / ".ddflow/worktrees/T1"
    _git(primary, "worktree", "add", "-q", "-b", "ddflow/T1", str(tree))
    return primary, tree


@pytest.fixture
def lane(made):
    """(primary, tree, the lane's temp folder), with shared data to protect in the primary."""
    primary, tree = made
    local = primary / ".ddflow/local"
    shutil.rmtree(local, ignore_errors=True)
    mine = local / "tmp" / LANE
    mine.mkdir(parents=True)
    (local / "tmp/lane-b").mkdir()
    (local / "tmp/lane-b/theirs").write_text("theirs\n")
    (local / "shared.json").write_text("{}\n")
    (local / "folder").mkdir()
    if not (primary / "link").is_symlink():
        (primary / "link").symlink_to(tree)
    lease = {"T1": {"holder": LANE, "worktree": ".ddflow/worktrees/T1"}}
    (local / "lease-snapshot.json").write_text(json.dumps({"data": {"leases": lease}}))
    con = sqlite3.connect(local / "q.db")
    con.execute("create table t(x)")
    con.commit()
    con.close()
    return primary, tree, mine


def _files(primary: Path) -> dict[str, bytes]:
    """The project's own files, without the lane's folder and tree."""
    skip = (primary / ".ddflow/worktrees", primary / ".ddflow/local/tmp" / LANE)
    return {
        str(p.relative_to(primary)): p.read_bytes()
        for p in sorted(primary.rglob("*"))
        if p.is_file()
        and not any(p.is_relative_to(s) for s in skip)
        and "__pycache__" not in p.parts
    }


def _run(lane, code: str, **env: str) -> str:
    primary, tree, mine = lane
    text = RUN.format(tree=str(tree), primary=str(primary), lane=str(mine), code=code)
    base = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    done = subprocess.run(
        [sys.executable, "-P", "-c", text],
        cwd=tree,
        env={**base, **env},
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert done.returncode == 0, done.stderr[-800:]
    return done.stdout.strip()
