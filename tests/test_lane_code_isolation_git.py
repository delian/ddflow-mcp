"""git, started by unreviewed ddflow code: what it may ask, change and write (bug B273df54c32).
The rest of the guard is tests/test_lane_code_isolation.py.
"""

from __future__ import annotations

import os

import lane_isolation_support as S
import pytest

# -- git -----------------------------------------------------------------------------------

lane, made = S.lane, S.made  # the fixtures
_files, _git, _run = S._files, S._git, S._run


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
        "tag --list -- x",
        "archive HEAD .gitignore",
        "ls-files -o",
        "var GIT_COMMITTER_IDENT",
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
        "tag -- --list",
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
        "g('clone', '-q', '--config=core.worktree=' + str(P), str(L/'o6'), str(L/'o6d'))",
    ],
    ids=[
        "an included file",
        "variables",
        "an included file by option",
        "another section",
        "a comment",
        "a clone",
        "a clone, attached",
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


def test_settings_kept_in_the_project_stop_no_other_work(lane):
    """The suite's own scratch home may name such a file: `init` and `commit` do not write it."""
    env = "{**os.environ, 'GIT_CONFIG_GLOBAL': str(P/'.git/config')}"
    code = f"subprocess.run(['git', 'init', '-q', str(L/'o9')], check=True, env={env})"
    assert _run(lane, code) == "done"


def test_settings_are_not_kept_in_the_project(lane):
    make = "subprocess.run(['git', 'init', '-q', str(L/'o8')], check=True); "
    put = "subprocess.run(['git', 'config', '--glob', 'user.name', 'y'], cwd=L/'o8', check=True, "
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


def test_a_repository_without_a_checkout_is_one_of_its_own(lane):
    git = "g = lambda *a: subprocess.run(['git', *a], check=True, capture_output=True); "
    git += "g('clone', '-q', '--bare', str(P), str(L/'bare')); "
    own = "g('-C', str(L/'bare'), 'worktree', 'add', '-b', 'x', str(L/'wt'), 'main'); "
    assert _run(lane, git + own + "g('-C', str(L/'bare'), 'worktree', 'prune')") == "done"
    assert _run(lane, "subprocess.run(['git', 'branch', 'x'], cwd=P/'.git')").startswith("Unrev")


def test_a_repository_of_its_own_may_keep_its_data_apart(lane):
    code = "subprocess.run(['git', 'init', '-q', '--separate-git-dir', str(L/'s.git'), str(L/'s')], check=True)"
    assert _run(lane, code) == "done"


def test_a_bundle_is_written_to_the_lane_and_read(lane):
    git = "g = lambda *a: subprocess.run(['git', *a], cwd=%s, check=True, capture_output=True); "
    own = git % "P" + "g('bundle', 'create', str(L/'b'), 'main')"
    assert _run(lane, own) == "done"
    assert _run(lane, git % "L" + "g('bundle', 'list-heads', str(L/'b'))") == "done"
    before = _files(lane[0])
    shared = "g('bundle', 'create', str(P/'.ddflow/local/shared.json'), 'main')"
    assert _run(lane, git % "P" + shared).startswith("UnreviewedWrite")
    versioned = shared.replace("'create', ", "'create', '--version', '2', ")
    assert _run(lane, git % "P" + versioned).startswith("UnreviewedWrite")
    assert _files(lane[0]) == before


@pytest.mark.parametrize("words", ["'add', '--detach', {}, 'main'", "'add', '-b', 'y', {}, 'main'"])
def test_a_repository_of_the_lane_makes_no_checkout_in_the_project(lane, words):
    git = "g = lambda *a: subprocess.run(['git', *a], check=True, capture_output=True); "
    git += "g('clone', '-q', '--bare', str(P), str(L/'b2')); "
    add = "g('-C', str(L/'b2'), 'worktree', " + words.format("str(P/'elsewhere')") + ")"
    assert _run(lane, git + add).startswith("UnreviewedWrite")
    assert not (lane[0] / "elsewhere").exists()


def test_files_are_merged_where_they_lie(lane):
    """`merge-file` needs no repository: in a plain folder of the lane it is none of the project's."""
    make = "[(L/n).write_text('a\\n') for n in 'xyz']; "
    merge = "subprocess.run(['git', 'merge-file', '-q', %s, 'y', 'z'], cwd=L, check=True)"
    assert _run(lane, make + merge % "'x'") == "done"
    before = _files(lane[0])
    for option in ("'-L', 'x'", "'-Lupstream'", "'-L', '--stdout'", "'--marker-size', '7'", "'--'"):
        shared = f"{option}, str(P/'.ddflow/local/shared.json')"
        assert _run(lane, make + merge % shared).startswith("UnreviewedWrite"), option
    assert _files(lane[0]) == before
    ask = "subprocess.run(['git', 'merge-file', '-qp', str(P/'.ddflow/local/shared.json'), "
    ask += "'y', 'z'], cwd=L, capture_output=True)"
    assert _run(lane, make + ask) == "done" and _files(lane[0]) == before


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


_PIN = """[[pin]]
name = "p"
files = ["pin.txt"]
check = ["grep", "-q", "new", "pin.txt"]
regen = ["cp", "source.txt", "pin.txt"]
"""


def test_the_pins_of_the_lanes_scratch_merge_are_recorded_again(lane):
    """The after-merge pin check of a ci run (Bfe8d5ff2a2): it takes no lock in the project's git
    folder, because the temporary worktree is that run's own."""
    primary, _tree, mine = lane
    before = _files(primary)
    files = {".ddflow/pins.toml": _PIN, "source.txt": "new\n", "pin.txt": "old\n"}
    write = f"[((L/'ci'/n).parent.mkdir(exist_ok=True), (L/'ci'/n).write_text(t)) for n, t in {files!r}.items()]"
    git = "subprocess.run(['git', '-C', {}, *{!r}], check=True, capture_output=True)"
    code = "; ".join(
        [
            "os.environ.pop('PYTEST_XDIST_WORKER', None)",  # under which pins are never recorded
            git.format("str(P)", ["worktree", "add", "-q", "--detach", str(mine / "ci"), "main"]),
            write,
            git.format("str(L/'ci')", ["add", "-f", *files]),
            git.format("str(L/'ci')", ["commit", "-qm", "pins"]),
            "from ddflow.services.ci import scratch as S",
            "S._regen_after_merge(L/'ci')",
            "print((L/'ci/pin.txt').read_text().strip())",
        ]
    )
    try:
        assert _run(lane, code).splitlines() == ["new", "done"]
        assert not list((primary / ".git").rglob("ddflow-pins.lock"))
        assert {k: v for k, v in _files(primary).items() if not k.startswith(".git/")} == {
            k: v for k, v in before.items() if not k.startswith(".git/")
        }
    finally:
        _git(primary, "worktree", "remove", "--force", str(mine / "ci"))
