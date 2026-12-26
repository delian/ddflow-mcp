"""Unreviewed ddflow code (a linked worktree's) reads the real project and writes nothing in it
(bug B273df54c32). Every project here is made in a temporary folder.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import lane_isolation_support as S
import pytest

from ddflow.services import tmproot as TR

SHARED = {
    "write": "(P/'.ddflow/local/shared.json').write_text('x')",
    "append": "open(P/'.ddflow/local/shared.json', 'a').write('x')",
    "new file": "(P/'.ddflow/local/new.json').write_text('x')",
    "remove": "(P/'.ddflow/local/shared.json').unlink()",
    "remove by directory": (
        "os.unlink('shared.json', dir_fd=os.open(P/'.ddflow/local', os.O_RDONLY))"
    ),
    "replace": "(L/'a').write_text('x'); os.replace(L/'a', P/'.ddflow/local/shared.json')",
    "move away": "os.rename(P/'.ddflow/local/shared.json', L/'b')",
    "folder": "(P/'.ddflow/local/made').mkdir()",
    "remove a folder": "shutil.rmtree(P/'.ddflow/local/folder')",
    "mode": "os.chmod(P/'.ddflow/local/shared.json', 0o600)",
    "database": "sqlite3.connect(P/'.ddflow/local/q.db').execute('insert into t values(1)')",
    "source": "(P/'ddflow/__init__.py').write_text('x')",
    "the time of a link": ("os.utime(P/'link', (1, 1), follow_symlinks=False)"),
    "mode of an open file": "os.chmod(os.open(P/'.ddflow/local/shared.json', os.O_RDONLY), 0o600)",
    "open by directory": (
        "os.write(os.open('shared.json', os.O_WRONLY, dir_fd=os.open(P/'.ddflow/local', "
        "os.O_RDONLY)), b'x')"
    ),
    "open a link by directory": (
        "(L/'k').symlink_to(P/'.ddflow/local/shared.json'); "
        "os.open('k', os.O_WRONLY, dir_fd=os.open(L, os.O_RDONLY))"
    ),
    "a database by another spelling": (
        "sqlite3.connect('file:' + str(P/'.ddflow/local/q.db').replace('q', '%71') + '?mode=rw', "
        "uri=True).execute('insert into t values(1)')"
    ),
    "a database on this host": (
        "sqlite3.connect('file://localhost%s?mode=rw' % (P/'.ddflow/local/q.db'), uri=True)"
        ".execute('insert into t values(1)')"
    ),
    "a database in two modes": (
        "sqlite3.connect('file:%s?mode=ro&mode=rw' % (P/'.ddflow/local/q.db'), uri=True)"
    ),
    "another lane": "(P/'.ddflow/local/tmp/lane-b/theirs').unlink()",
    "up from the lane": "(L/'..'/'..'/'shared.json').write_text('x')",
    "a link to a file": (
        "(L/'l').symlink_to(P/'.ddflow/local/shared.json'); (L/'l').write_text('x')"
    ),
    "a link to a folder": ("(L/'d').symlink_to(P/'.ddflow/local'); (L/'d'/'shared.json').unlink()"),
    "a second name": "os.link(P/'.ddflow/local/shared.json', L/'h'); (L/'h').write_text('x')",
    "a second name through a link": (
        "(L/'l2').symlink_to(P/'.ddflow/local/shared.json'); d = os.open(L, os.O_RDONLY); "
        "os.link('l2', 'h2', src_dir_fd=d, dst_dir_fd=d, follow_symlinks=True); "
        "(L/'h2').write_text('x')"
    ),
    "the lane's folder itself": "L.rmdir()",
    "beneath": (
        "from ddflow.adapters.fsio_beneath import write_beneath as w; "
        "w(P/'.ddflow/local', 'shared.json', b'x', mode=0o600)"
    ),
    "exclusive": (
        "from ddflow.adapters.fs import write_file_exclusive as w; "
        "w(P/'.ddflow/local/new2.json', b'x', mode=0o600)"
    ),
}

lane, made = S.lane, S.made  # the fixtures
LANE, ROOT, _files, _run = S.LANE, S.ROOT, S._files, S._run


@pytest.mark.parametrize("code", SHARED.values(), ids=SHARED)
def test_shared_data_is_never_changed(lane, code):
    before = _files(lane[0])
    said = _run(lane, code)
    assert said.startswith("Unreviewed"), said
    assert "Nothing was written" in said and "-P -m ddflow" in said
    assert _files(lane[0]) == before


ALLOWED = {
    "a file by directory, from inside the project": (
        "os.chdir(P); d = os.open(L, os.O_RDONLY); "
        "os.close(os.open('x', os.O_WRONLY | os.O_CREAT, 0o600, dir_fd=d)); "
        "assert (L/'x').exists() and not (P/'x').exists()"
    ),
    "a file in the lane's folder": "(L/'x').write_text('1'); (L/'x').unlink()",
    "a nameless file there": "import tempfile; tempfile.TemporaryFile(dir=L).write(b'1')",
    "a folder there": "(L/'e'/'f').mkdir(parents=True); shutil.rmtree(L/'e')",
    "its own tree": "(T/'note').write_text('1'); (T/'note').unlink()",
    "outside the project": "p = P.parent/'other'; p.write_text('1'); p.unlink()",
    "a read": "assert (P/'.ddflow/local/shared.json').read_text() == '{}\\n'",
    "a read-only database": (
        "sqlite3.connect('file:%s?mode=ro' % (P/'.ddflow/local/q.db'), uri=True)"
        ".execute('select * from t')"
    ),
    "a database in memory": (
        "os.chdir(P); sqlite3.connect('file::memory:?cache=shared', uri=True)"
        ".execute('create table t(x)')"
    ),
    "a folder that is there": "(P/'.ddflow/local').mkdir(parents=True, exist_ok=True)",
    "a file that is not there": "(P/'.ddflow/local/none').unlink(missing_ok=True)",
}


@pytest.mark.parametrize("code", ALLOWED.values(), ids=ALLOWED)
def test_what_a_lane_needs_still_works(lane, code):
    before = _files(lane[0])
    assert _run(lane, code) == "done"
    assert _files(lane[0]) == before


@pytest.mark.parametrize(
    "code",
    [
        "(L/'a').symlink_to(L/'b'); (L/'b').symlink_to(L/'a'); (L/'a').write_text('x')",
        "(L/'g').mkdir(); os.chdir(L/'g'); os.rmdir(L/'g'); open('x', 'w')",
    ],
    ids=["a loop of links", "a removed working directory"],
)
def test_the_system_says_what_is_wrong_with_a_broken_path(lane, code):
    said = _run(lane, code)
    assert said and not said.startswith("Unreviewed") and said != "done"


def test_the_lane_is_never_taken_from_the_environment(lane):
    primary, _tree, mine = lane
    theirs = str(primary / ".ddflow/local/tmp/lane-b")
    env = {"TMPDIR": theirs, "DDFLOW_AGENT": "lane-b", "DDFLOW_LANE": "lane-b"}
    env |= {"DDFLOW_TMP_ROOT": str(primary / ".ddflow/local"), "DDFLOW_LAUNCH_ROOT": str(primary)}
    assert _run(lane, "(P/'.ddflow/local/tmp/lane-b/theirs').unlink()", **env).startswith("Unrev")
    assert _run(lane, "(P/'.ddflow/local/shared.json').unlink()", **env).startswith("Unreviewed")
    assert _run(lane, "(L/'x').write_text('1')", **env) == "done" and (mine / "x").exists()


def test_without_a_lease_no_folder_is_the_lanes(lane):
    (lane[0] / ".ddflow/local/lease-snapshot.json").unlink()
    assert _run(lane, "(L/'x').write_text('1')").startswith("UnreviewedWrite")


@pytest.mark.parametrize(
    "query", ["mode=ro", "immutable=1", "mode=rw&mode=ro", "mode=rw&immutable=1"]
)
def test_a_database_sqlite_opens_to_read_is_read(lane, query):
    db = f"'file:%s?{query}' % (P/'.ddflow/local/q.db')"
    assert _run(lane, f"sqlite3.connect({db}, uri=True).execute('select * from t')") == "done"
    before = _files(lane[0])
    said = _run(lane, f"sqlite3.connect({db}, uri=True).execute('insert into t values(1)')")
    assert "readonly database" in said and _files(lane[0]) == before


def test_a_lane_folder_that_is_a_link_is_none(lane):
    primary, _tree, mine = lane
    mine.rmdir()
    mine.symlink_to(primary / ".ddflow/local")
    assert _run(lane, "(L/'shared.json').write_text('x')").startswith("UnreviewedWrite")
    assert (primary / ".ddflow/local/shared.json").read_text() == "{}\n"


# -- who is guarded ------------------------------------------------------------------------


def _says(tree: Path) -> str:
    done = subprocess.run(
        [
            sys.executable,
            "-P",
            "-c",
            "import ddflow.adapters.unreviewed as u; print(u.active() and u.active().tree)",
        ],
        env={**os.environ, "PYTHONPATH": str(tree)},
        capture_output=True,
        text=True,
        timeout=60,
    )
    return done.stdout.strip()


def test_a_checkout_of_its_own_with_a_git_file_is_not_guarded(tmp_path):
    """A submodule and `--separate-git-dir` have a `.git` file too, and no primary checkout."""
    keep = shutil.ignore_patterns("__pycache__")
    shutil.copytree(ROOT / "ddflow", tmp_path / "own" / "ddflow", ignore=keep)
    where = ["--separate-git-dir", str(tmp_path / "elsewhere.git"), str(tmp_path / "own")]
    subprocess.run(["git", "init", "-q", *where], check=True)
    assert (tmp_path / "own/.git").is_file() and _says(tmp_path / "own") == "None"


def test_only_code_in_a_linked_worktree_is_guarded(made, tmp_path):
    primary, tree = made
    assert _says(tree) == str(tree.resolve()) and _says(primary) == "None"
    shutil.copytree(
        tree / "ddflow", tmp_path / "ddflow", ignore=shutil.ignore_patterns("__pycache__")
    )
    assert _says(tmp_path) == "None"


def test_no_variable_is_read_by_the_guard():
    parts = sorted((ROOT / "ddflow/adapters").glob("unreviewed*.py"))
    text = "".join(p.read_text(encoding="utf-8") for p in parts)
    assert set(re.findall(r'"(GIT_[A-Z_]+)', text)) == {
        "GIT_DIR", "GIT_CONFIG_PARAMETERS", "GIT_WORK_TREE", "GIT_OPTIONAL_LOCKS", "GIT_CONFIG_COUNT", "GIT_CONFIG_KEY_",
        "GIT_CONFIG_VALUE_", "GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM", "GIT_COMMON_DIR", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY",
    }  # fmt: skip
    assert "environ" not in text.replace("environment", "") and "DDFLOW_" not in text


@pytest.mark.parametrize(
    "lane_id", ["impl-x", "a b/c", "..", "", "m" * 60, "Monster3-bridge-" + "é" * 40]
)
def test_the_folder_name_is_the_one_the_installed_ddflow_uses(lane_id):
    from ddflow.adapters.unreviewed import folder_name

    assert folder_name(lane_id) == TR.lane_name(lane_id)


# -- whole commands ------------------------------------------------------------------------


def _ddflow(lane, *args: str) -> subprocess.CompletedProcess:
    primary, tree, _mine = lane
    keep = {
        k: v for k, v in os.environ.items() if not k.startswith("DDFLOW_") or "OFF" in v.upper()
    }
    env = {**keep, "PYTHONPATH": str(tree), "DDFLOW_CI_FULL_SUITE_INTERVAL_S": "0"}
    return subprocess.run(
        [sys.executable, "-P", "-m", "ddflow", "--repo", str(primary), "--agent", LANE, *args],
        cwd=tree,
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
    )


@pytest.mark.parametrize(
    "read", ["brief", "recall refund", "next", "status", "list task", "show X1"]
)
def test_a_read_answers_and_leaves_no_trace(lane, read):
    _events(lane[0])
    before = _files(lane[0])
    done = _ddflow(lane, *read.split())
    assert done.returncode == 0, done.stderr[-1500:]
    assert "X1" in done.stdout or read == "status"
    assert _files(lane[0]) == before


@pytest.mark.parametrize(
    "write", ["task add X2 --title two", "bug found --summary broken", "session note --text hi"]
)
def test_a_write_is_refused_with_the_command_to_run(lane, write):
    _events(lane[0])
    before = _files(lane[0])
    done = _ddflow(lane, *write.split())
    assert done.returncode == 3, (done.returncode, done.stderr[-1500:])
    assert f"-P -m ddflow --repo {lane[0]} --agent {LANE} {write}" in done.stderr
    assert _files(lane[0]) == before


def _events(primary: Path) -> None:
    folder = primary / ".ddflow/events"
    if folder.exists():
        return
    folder.mkdir(parents=True)
    rows = [
        {
            "kind": "task.added",
            "subject": "X1",
            "data": {"title": "Refund a card payment", "tags": ["no-deps"]},
        },
    ]
    with (folder / "seed.jsonl").open("w") as f:
        for n, row in enumerate(rows, 1):
            row |= {
                "id": f"seed{n}",
                "agent": "seed",
                "lamport": n,
                "schema": 1,
                "ts": "2026-01-01T00:00:00Z",
            }
            f.write(json.dumps(row) + "\n")
