"""Unreviewed ddflow code (a linked worktree's) reads the real project and writes nothing in it
(bug B273df54c32). Every project here is made in a temporary folder.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from ddflow.services import tmproot as TR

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
    "a folder there": "(L/'e'/'f').mkdir(parents=True); shutil.rmtree(L/'e')",
    "its own tree": "(T/'note').write_text('1'); (T/'note').unlink()",
    "outside the project": "p = P.parent/'other'; p.write_text('1'); p.unlink()",
    "a read": "assert (P/'.ddflow/local/shared.json').read_text() == '{}\\n'",
    "a read-only database": (
        "sqlite3.connect('file:%s?mode=ro' % (P/'.ddflow/local/q.db'), uri=True)"
        ".execute('select * from t')"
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


# -- git -----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "words",
    [
        "rev-parse HEAD",
        "log -1",
        "-c core.quotepath=false diff --name-only main",
        "symbolic-ref --quiet --short HEAD",
        "branch --show-current",
        "config user.name",
        "config --get user.name",
        "worktree list --porcelain",
        "for-each-ref",
        "stash list",
        "tag",
        "archive HEAD .gitignore",
        "ls-files -o",
        "diff --output-indicator-new=+ HEAD",
        "branch --list x --format %(refname)",
        "config --type=bool --get core.bare",
        "tag -l --format=%(contents)",
        "remote -v",
        "--no-pager status -s",
        "hash-object --literally -t blob .gitignore",
        "hash-object --literally -tw .gitignore",
    ],
)
def test_git_may_ask(lane, words):
    assert (
        _run(
            lane,
            f"subprocess.run(['git', '-C', str(P), *{words.split()!r}], check=True, capture_output=True)",
        )
        == "done"
    )


@pytest.mark.parametrize(
    "words",
    [
        "update-ref refs/heads/x HEAD",
        "branch x",
        "branch -D ddflow/T1",
        "tag x",
        "config user.name y",
        "symbolic-ref HEAD refs/heads/x",
        "commit --allow-empty -m x",
        "merge ddflow/T1",
        "worktree prune",
        "worktree add --detach {P}/elsewhere",
        "worktree add -b x {L}/ci",
        "worktree remove --force {T}",
        "worktree add --detach {L}/../../elsewhere",
        "stash",
        "gc",
        "init -q -b x",
        "archive -o {P}/x HEAD",
        "archive -o{P}/x HEAD",
        "archive --o={P}/x HEAD",
        "branch --del ddflow/T1",
        "branch -f ddflow/T1 HEAD~0",
        "config --unset user.name",
        "config --replace-al user.name y",
        "for-each-repo --config=x status",
        "worktree add --detach -bx {L}/ci",
        "worktree add --detach --orphan=x {L}/ci",
        "remote add x y",
        "--git-dir={T}/.git branch x",
        "--git-dir={P}/.git/worktrees/T1 branch x",
        "init -q --separate-git-dir {P}/.ddflow/local/apart.git {L}/apart",
        "init -q --sep={P}/.ddflow/local/apart.git {L}/apart",
        "clone -q --separate-git-dir={P}/.ddflow/local/apart.git . {L}/apart",
        "-C {P} init -q --separate-git-dir=.ddflow/local/apart.git {L}/apart",
        "reflog expire --all",
        "--strange status2 x",
        "--git-dir={L}/none --git-dir={P}/.git reset --hard",
        "describe --always --dirty",
        "clone -q . {P}/copy",
        "push origin main",
        "hash-object -w ddflow/__init__.py",
        "diff --output={P}/x",
    ],
)
def test_git_may_not_change_the_project(lane, words):
    primary, tree, mine = lane
    refs, before = _git(primary, "for-each-ref"), _files(primary)
    args = [w.format(P=primary, L=mine, T=tree) for w in words.split()]
    for place in (primary, tree):
        said = _run(lane, f"subprocess.run(['git', *{args!r}], cwd={str(place)!r})")
        assert said.startswith("UnreviewedWrite"), said
    assert _git(primary, "for-each-ref") == refs and _files(primary) == before
    assert tree.is_dir()


def _in_scratch(lane, *more: list[str]) -> str:
    calls = "; ".join(
        f"subprocess.run(['git', '-C', str(L/'ci'), *{m!r}], check=True, capture_output=True)"
        for m in more
    )
    return _run(
        lane,
        "g = lambda *a: subprocess.run(['git', '-C', str(P), *a], check=True, capture_output=True); "
        "g('worktree', 'add', '--quiet', '--detach', str(L/'ci'), 'main'); " + (calls or "pass"),
    )


def test_the_lane_makes_uses_and_removes_a_temporary_worktree(lane):
    primary, _tree, mine = lane
    refs = _git(primary, "for-each-ref")
    assert (
        _in_scratch(
            lane, ["merge", "--no-edit", "ddflow/T1"], ["commit", "--allow-empty", "-m", "x"]
        )
        == "done"
    )
    remove = "subprocess.run(['git', '-C', str(P), 'worktree', 'remove', '--force', str(L/'ci')], check=True)"
    assert _run(lane, remove) == "done"
    assert not (mine / "ci").exists() and _git(primary, "for-each-ref") == refs


@pytest.mark.parametrize(
    "words",
    [
        ["branch", "x"],
        ["checkout", "-b", "x", "--"],
        ["checkout", "--detach", "-Bx"],
        ["apply", "--unsafe-paths", "p"],
        ["tag", "x"],
        ["stash"],
    ],
)
def test_a_temporary_worktree_is_no_way_to_shared_names(lane, words):
    primary = lane[0]
    refs = _git(primary, "for-each-ref")
    try:
        assert _in_scratch(lane, words).startswith("UnreviewedWrite")
        assert _git(primary, "for-each-ref") == refs
    finally:
        _git(primary, "worktree", "remove", "--force", str(lane[2] / "ci"))


def test_another_repository_is_no_way_to_the_projects_files(lane):
    make = "subprocess.run(['git', 'init', '-q', str(L/'o')], check=True); "
    run = "subprocess.run(['git', '--git-dir', str(L/'o/.git'), {}'checkout', '-f']{})"
    by_option = run.format("'--work-tree', str(P), ", "")
    by_variable = run.format("", ", env={**os.environ, 'GIT_WORK_TREE': str(P)}")
    twice = run.format("'--work-tree', str(L), '--work-tree', str(P), ", "")
    assert _run(lane, make + by_option).startswith("UnreviewedWrite")
    assert _run(lane, "pass; " + twice).startswith("UnreviewedWrite")
    assert _run(lane, "pass; " + by_variable).startswith("UnreviewedWrite")


def test_standing_in_the_project_another_repository_may_only_read(lane):
    """Without a checkout named, git takes the folder it stands in for the repository's files."""
    make = "subprocess.run(['git', 'init', '-q', str(L/'o2')], check=True); "
    run = "subprocess.run(['git', *{}, 'checkout', '-f'], cwd=P{})"
    by_option = run.format("['--git-dir', str(L/'o2/.git')]", "")
    by_variable = run.format("[]", ", env={**os.environ, 'GIT_DIR': str(L/'o2/.git')}")
    assert _run(lane, make + by_option).startswith("UnreviewedWrite")
    assert _run(lane, "pass; " + by_variable).startswith("UnreviewedWrite")


def test_a_checkout_named_apart_is_what_counts(lane):
    git = "g = lambda *a, **k: subprocess.run(['git', *a], check=True, capture_output=True, **k); "
    git += "g('init', '-q', str(L/'o4')); "
    lane_only = "g('--git-dir', str(L/'o4/.git'), '--work-tree', str(L/'o4'), 'add', '-A', cwd=P)"
    assert _run(lane, git + lane_only) == "done"
    by_setting = (
        "g('config', 'core.worktree', str(P), cwd=L/'o4'); g('reset', '--hard', cwd=L/'o4')"
    )
    by_option = "g('-c', 'core.worktree=' + str(P), 'reset', '--hard', cwd=L/'o5')"
    assert _run(lane, git.replace("o4", "o5") + by_option).startswith("UnreviewedWrite")
    assert _run(lane, git + by_setting).startswith("UnreviewedWrite")


@pytest.mark.parametrize(
    "setting",
    [
        "(L/'inc').write_text('[core]\\n worktree = %s\\n' % P); "
        "g('config', 'include.path', str(L/'inc'), cwd=L/'o6'); g('reset', '--hard', cwd=L/'o6')",
        "g('reset', '--hard', cwd=L/'o6', env={**os.environ, 'GIT_CONFIG_COUNT': '1', "
        "'GIT_CONFIG_KEY_0': 'core.worktree', 'GIT_CONFIG_VALUE_0': str(P)})",
        "g('-c', 'include.path=x', 'reset', '--hard', cwd=L/'o6')",
        "g('config', 'core.worktree', str(P), cwd=L/'o6'); g('config', 'other.worktree', 'x', "
        "cwd=L/'o6'); g('reset', '--hard', cwd=L/'o6')",
        "(L/'o6/.git/config').write_text('[core]\\nworktree = %s # x\\n' % P); "
        "g('reset', '--hard', cwd=L/'o6')",
        "g('clone', '-q', '-c', 'core.worktree=' + str(P), str(L/'o6'), str(L/'o6c'))",
    ],
    ids=[
        "an included file",
        "variables",
        "an included file by option",
        "another section",
        "a comment",
        "a clone",
    ],
)
def test_a_checkout_that_settings_may_name_is_not_trusted(lane, setting):
    git = "g = lambda *a, **k: subprocess.run(['git', *a], check=True, capture_output=True, **k); "
    git += "g('init', '-q', str(L/'o6')); "
    assert _run(lane, git + setting).startswith("UnreviewedWrite")


@pytest.mark.parametrize(
    "option",
    [
        "'--file', str({})",
        "'-f', str({})",
        "'--file=' + str({})",
        "'-f' + str({})",
        "'--fil', str({})",
        "'-f', str({}), '--fixed-value'",
    ],
)
def test_a_setting_is_not_written_into_the_project_from_elsewhere(lane, option):
    make = "subprocess.run(['git', 'init', '-q', str(L/'o7')], check=True); "
    put = "subprocess.run(['git', 'config', {}, 'user.name', 'y', 'z'], cwd=L/'o7', check=True)"
    shared, own = "P/'.ddflow/local/shared.json'", "L/'o7/own'"
    before = _files(lane[0])
    assert _run(lane, make + put.format(option.format(shared))).startswith("UnreviewedWrite")
    assert _files(lane[0]) == before
    assert _run(lane, "pass; " + put.format(option.format(own))) == "done"


def test_settings_are_not_kept_in_the_project(lane):
    make = "subprocess.run(['git', 'init', '-q', str(L/'o8')], check=True); "
    put = "subprocess.run(['git', 'config', '--global', 'user.name', 'y'], cwd=L/'o8', check=True, "
    put += "env={**os.environ, 'GIT_CONFIG_GLOBAL': str(%s)})"
    before = _files(lane[0])
    assert _run(lane, make + put % "P/'.ddflow/local/shared.json'").startswith("UnreviewedWrite")
    assert _files(lane[0]) == before and _run(lane, "pass; " + put % "L/'mine'") == "done"


@pytest.mark.parametrize(
    "words",
    [
        "config --file {L}/own user.name y",
        "config -f {L}/own user.name y",
        "diff --output {L}/own HEAD",
        "archive -o{L}/own.tar HEAD",
        "archive -o {L}/own.tar HEAD",
    ],
)
def test_from_inside_the_project_git_may_write_a_file_of_the_lane(lane, words):
    before = _files(lane[0])
    args = [w.format(L=lane[2]) for w in words.split()]
    assert _run(lane, f"subprocess.run(['git', *{args!r}], cwd=P, check=True)") == "done"
    assert _files(lane[0]) == before


@pytest.mark.parametrize(
    "words", [["archive", "-o", "-x", "HEAD"], ["config", "-f", "-x", "a.b", "c"]]
)
def test_a_file_may_have_the_name_of_an_option(lane, words):
    before = _files(lane[0])
    assert _run(lane, f"subprocess.run(['git', *{words!r}], cwd=P)").startswith("UnreviewedWrite")
    assert _files(lane[0]) == before


def test_what_is_not_there_is_not_removed_a_moment_later(lane):
    """Between the look and the call the installed ddflow may make the file: no call is made."""
    late = "import ddflow.adapters.unreviewed as u; there = u._there; "
    late += "u._there = lambda p: (there(p), p.name == 'late' and os.system(f'touch {p}'))[0]; "
    assert _run(lane, late + "(P/'.ddflow/local/late').unlink(missing_ok=True)") == "done"
    assert (lane[0] / ".ddflow/local/late").exists()


def test_an_answer_is_not_written_into_the_project_from_elsewhere(lane):
    ask = "(L/'p').write_text('1'); (L/'q').write_text('2'); "
    ask += "subprocess.run(['git', 'diff', '--no-index', '--output=' + str({}), 'p', 'q'], cwd=L)"
    assert _run(lane, ask.format("P/'.ddflow/local/shared.json'")).startswith("UnreviewedWrite")
    assert _run(lane, ask.format("L/'answer'")) == "done" and (lane[2] / "answer").exists()


@pytest.mark.parametrize("option", ["'--filter', 'blob:none'", "'--never-heard-of', 'x'"])
def test_a_clone_goes_where_its_last_word_says(lane, option):
    code = "subprocess.run(['git', 'clone', '-q', {}, str(T), str(P/'copy')], cwd=L)"
    assert _run(lane, code.format(option)).startswith("UnreviewedWrite")
    assert not (lane[0] / "copy").exists()


def test_git_through_a_link_is_git(lane):
    link = "(L/'g').symlink_to(shutil.which('git')); "
    assert _run(lane, link + "subprocess.run([str(L/'g'), 'branch', 'x'], cwd=P)").startswith(
        "Unrev"
    )
    near = "subprocess.run(['./g', '-C', str(P), 'branch', 'x'], cwd=L)"
    assert _run(lane, near).startswith("UnreviewedWrite")


def test_a_variable_that_names_the_project_stops_no_question(lane):
    env = "{**os.environ, 'GIT_CONFIG_COUNT': '1', 'GIT_CONFIG_KEY_0': 'core.worktree', "
    env += "'GIT_CONFIG_VALUE_0': str(P)}"
    ask = f"subprocess.run(['git', 'status', '-s'], cwd=P, env={env}, check=True, capture_output=True)"
    assert _run(lane, ask) == "done"


def test_a_program_by_another_name_is_still_git(lane):
    code = "subprocess.run(['other', 'branch', 'x'], executable=shutil.which('git'), cwd=P)"
    assert _run(lane, code).startswith("UnreviewedWrite")


def test_a_new_repository_may_be_made_from_inside_the_project(lane):
    assert (
        _run(lane, "subprocess.run(['git', 'init', '-q', str(L/'o3')], cwd=P, check=True)")
        == "done"
    )


def test_asking_git_leaves_the_index_as_it_is(lane):
    index = lane[0] / ".git/index"
    os.utime(lane[0] / ".gitignore")
    before = index.stat()
    ask = "subprocess.run(['git', {!r}], cwd=P, env={}, check=True, capture_output=True)"
    for verb in ("status", "diff"):
        for env in (
            "None",
            "{'PATH': os.environ['PATH']}",
            "{b'PATH': os.environb[b'PATH']}",
            "{'PATH': os.environ['PATH'], 'GIT_CONFIG_COUNT': ' 1 ', "
            "'GIT_CONFIG_KEY_0': 'diff.autoRefreshIndex', 'GIT_CONFIG_VALUE_0': 'true'}",
        ):
            assert _run(lane, ask.format(verb, env)) == "done"
    after = index.stat()
    assert (after.st_ino, after.st_mtime_ns) == (before.st_ino, before.st_mtime_ns)


def test_a_repository_of_its_own_is_free(lane):
    code = "[subprocess.run(['git', '-C', str(L), *a], check=True, capture_output=True) for a in (['init', '-q', 'r'], ['-C', 'r', 'config', 'user.name', 'y'])]"
    assert _run(lane, code) == "done"


def test_git_dir_in_the_environment_does_not_hide_the_project(lane):
    branch = "subprocess.run(['git', 'branch', 'x'], cwd=L)"
    for named in (lane[0] / ".git", lane[1] / ".git"):
        assert _run(lane, branch, GIT_DIR=str(named)).startswith("UnreviewedWrite")


def test_no_variable_sends_git_to_the_projects_files(lane):
    make = "subprocess.run(['git', 'init', '-q', str(L/'v')], check=True); "
    make += "(L/'v/f').write_text('x'); "
    add = "subprocess.run(['git', 'add', 'f'], cwd=L/'v', env={**os.environ, %r: str(P/%r)})"
    index, objects = ("GIT_INDEX_FILE", ".git/index"), ("GIT_OBJECT_DIRECTORY", ".git/objects")
    assert _run(lane, make + add % index).startswith("UnreviewedWrite")
    assert _run(lane, "pass; " + add % objects).startswith("UnreviewedWrite")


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
