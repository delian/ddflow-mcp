"""The discard guard judges the paths a `git checkout` / `git restore` names (B6f25cd0579).

It refused `git checkout -- <paths>` whenever a `.ddflow/events` shard held uncommitted lines,
for a path under `.ddflow` that is not the log (`.ddflow/config.toml`) and for any `git -C <dir>`
form. A live session's own shard is always dirty, so the named remedy (commit the shards) could
not be met. A discard whose every pathspec lies outside `.ddflow/events` loses no event line and
passes; every form that can reach the log, or that the guard cannot read, is still refused."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from ddflow.config import Config
from ddflow.services import forbidden as FB

_ID = ("-c", "user.name=a", "-c", "user.email=a@b")


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *_ID, *args], check=True)


@pytest.fixture(scope="module")
def repo(tmp_path_factory) -> Path:
    """A primary checkout whose committed event shard holds one uncommitted line, with a
    linked worktree `wt` beside it (outside the tree, like a scratch worktree)."""
    root = tmp_path_factory.mktemp("discard") / "primary"
    root.mkdir()
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    events = root / ".ddflow" / "events"
    events.mkdir(parents=True)
    (events / "shard.jsonl").write_text('{"id":"e1"}\n')
    (root / ".ddflow" / "config.toml").write_text("[a]\n")
    (root / ".claude").mkdir()
    (root / ".claude" / "settings.json").write_text("{}\n")
    (root / "docs").mkdir()
    (root / "docs" / "a.md").write_text("a\n")
    (root / "tests").mkdir()
    (root / "tests" / "test_x.py").write_text("x = 1\n")
    (root / "README.md").write_text("r\n")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "seed")
    _git(root, "worktree", "add", "-q", "--detach", str(root.parent / "wt"))
    (events / "shard.jsonl").write_text('{"id":"e1"}\n{"id":"e2"}\n')
    (root.parent / "link").symlink_to(root, target_is_directory=True)
    return root


def _check(cmd: str, cwd: Path):
    return FB.check(cmd, Config(), env={}, cwd=cwd)


#: Explicit pathspecs wholly outside `.ddflow/events`: no event line can be lost.
ALLOWED = [
    # the operator-approved discard of the 2026-12-16 evidence
    "git checkout -- .claude/settings.json .ddflow/config.toml",
    "git checkout -q -- .ddflow/config.toml",
    "git checkout HEAD -- .ddflow/config.toml",
    "git restore -- .ddflow/config.toml",
    "git restore --staged --worktree --source=HEAD -- .ddflow/config.toml",
    "git checkout -- './.ddflow/config.toml'",
    'git checkout -- ".claude/settings.json" README.md',
    "git checkout -- ':(top).ddflow/config.toml'",
    # the bug's own form: a named file in another checkout
    "git -C {wt} checkout -q -- tests/test_x.py",
    "git -C '{wt}' checkout -- tests/test_x.py",
    "git -C {wt} restore -- tests/test_x.py README.md",
    "git -C docs checkout -- a.md",
    "git -C docs -C .. checkout -- README.md",
    "git -C {root} checkout -- README.md",
    "git -C {link} checkout -- README.md",
    "git checkout -- {link}/README.md",
    # `git restore` names its pathspecs with or without `--`
    "git restore README.md",
    "git restore --source HEAD --staged --worktree README.md docs/a.md",
    "git restore -s HEAD~0 -- README.md",
    "cd docs && git checkout -- a.md",
    "git checkout -- README.md 2>/dev/null",
    "git restore README.md > /dev/null 2>&1",
    # a revision selector alone is a switch, not a path
    "git checkout 'HEAD^{{commit}}'",
    "git checkout main@{{u}}~2",
    "git checkout feature/x",
    # an attached or long-option branch name is no `-f` and no path
    "git switch -cfeature",
    "git checkout -bfeature",
    "git checkout -b fix-foo",
    "git switch -c feature-f",
    "git switch --force-create feature",
    "cd .ddflow && git checkout --orphan events",
    "git checkout --detach",
    # a revision selector is not a pathspec
    "git checkout stash@{{0}} README.md",
    "git checkout stash@{{0}} -- README.md",
    "git checkout @{{-1}}",
    "git restore -s stash@{{0}} README.md",
    "git restore --source HEAD@{{1}} -- README.md",
    "git restore --source=main@{{u}} README.md",
    "cd docs && git restore ../README.md",
]


@pytest.mark.parametrize("cmd", ALLOWED)
def test_discard_of_named_paths_outside_the_log_passes(repo, cmd):
    line = cmd.format(wt=repo.parent / "wt", root=repo, link=repo.parent / "link")
    assert _check(line, repo) is None, line


#: Forms that can discard an event line, or that the guard cannot read: still refused.
REFUSED = [
    # no pathspec at all
    "git restore",
    "git restore --staged --worktree",
    "git checkout --",
    "git restore --",
    "git checkout HEAD --",
    "git clean -fd",
    "git clean -fd --",
    # the whole tree, or a parent directory of the log
    "git checkout -- .",
    "git checkout .",
    "git restore .",
    "git restore -- ./",
    "git checkout -- .ddflow",
    "git checkout -- .ddflow/",
    "git restore .ddflow",
    "git checkout -- {root}",
    "git checkout -- {parent}",
    "git checkout -- docs/..",
    "git checkout -- README.md .",
    "git restore README.md -- .",
    "git restore . -- README.md",
    "cd docs && git checkout -- ..",
    # a pathspec inside the log
    "git checkout -- .ddflow/events",
    "git checkout -- .ddflow/events/shard.jsonl",
    "git checkout -- README.md .ddflow/events/shard.jsonl",
    "git checkout HEAD -- .ddflow/events/shard.jsonl",
    "git checkout .ddflow/events",
    "git checkout HEAD .ddflow/events",
    "git restore .ddflow/events/shard.jsonl",
    "git restore --source=HEAD -- docs/../.ddflow/events",
    "git checkout -- {root}/.ddflow/events/shard.jsonl",
    "git checkout -- .DDFLOW/Events/shard.jsonl",
    "git checkout -- ':(top).ddflow/events'",
    "git checkout -- ':/.ddflow/events'",
    # quoting does not hide the path
    "git checkout -- '.ddflow/events/shard.jsonl'",
    'git checkout -- ".ddflow/events"',
    "git checkout -- .ddflow/'events'/shard.jsonl",
    "git checkout -- \\.ddflow/events",
    "git checkout -- '.'",
    # relative to where git runs: `-C`, `cd`
    "git -C .ddflow checkout -- events",
    "git -C .ddflow/events checkout -- shard.jsonl",
    "git -C .ddflow/events restore shard.jsonl",
    "git -C '.ddflow/events' checkout -- shard.jsonl",
    "git -C docs checkout -- ../.ddflow/events",
    "git -C docs -C ../.ddflow checkout -- events/shard.jsonl",
    "git -C {root} checkout -- .",
    "git -C {root} checkout -- .ddflow/events/shard.jsonl",
    "git -C {wt} checkout -- {root}/.ddflow/events",
    "cd .ddflow && git checkout -- events",
    "cd .ddflow/events && git restore shard.jsonl",
    "cd .ddflow && git checkout events",
    # a directory or path the guard cannot read: fail closed
    "git -C $DIR checkout -- README.md",
    'git -C "$DIR" checkout -- README.md',
    "git -C ~/src checkout -- README.md",
    "git -Cdocs checkout -- a.md",
    "git --git-dir={root}/.git checkout -- README.md",
    "git --work-tree {root} checkout -- README.md",
    "GIT_DIR={root}/.git git checkout -- README.md",
    "GIT_WORK_TREE={root} git checkout -- README.md",
    "env -C .ddflow git checkout -- events",
    "git checkout HEAD@{{0}} $F",
    'git checkout stash@{{0}} "$F"',
    'cd "$D" && git checkout -- events',
    "cd $D && git restore events",
    "cd ~/src && git checkout -- README.md",
    "git checkout --fo main",
    "git checkout --forc main",
    "git switch --di main",
    "git switch --discard main",
    "git checkout -fb feature",
    "git checkout -- '.ddflow/@(events|other)/shard.jsonl'",
    "git checkout -- .ddflow/@(events|other)/shard.jsonl",
    "git restore .ddflow/+(events)/shard.jsonl",
    # one unreadable word may expand to the log
    "git checkout $F",
    'git checkout "$F"',
    "git checkout $REV README.md",
    "git checkout $F .",
    "git checkout ./$F",
    "echo .ddflow/events | xargs git checkout --",
    "echo .ddflow/events | xargs git checkout -- README.md",
    "echo . | xargs git restore README.md",
    "git checkout -- {link}",
    "git checkout -- {link}/.ddflow/events/shard.jsonl",
    "cd {link}/.ddflow/events && git checkout -- shard.jsonl",
    "git checkout -- $F",
    'git checkout -- "$F"',
    "git checkout -- ~/x",
    "git checkout -- {{README.md,.ddflow/events}}",
    # globs and pathspec magic that can match the log
    "git checkout -- '*.jsonl'",
    "git checkout -- '*'",
    "git restore '.ddflow/*'",
    "git checkout -- '.ddflow/ev?nts'",
    "git checkout -- '.ddflow/[e]vents'",
    "git checkout stash@{{0}} .ddflow/events",
    "git checkout '@{{*}}' README.md",
    "git restore -s stash@{{0}} .",
    "git restore -- ':!README.md'",
    "git restore -- ':(exclude)README.md'",
    "git restore -- ':(glob)**/*.jsonl'",
    "git restore -- ':(icase).DDFLOW/EVENTS'",
    # pathspecs the command line does not show
    "git checkout --pathspec-from-file=specs.txt",
    "git checkout --pathspec-from-file specs.txt",
    "git restore --pathspec-from-file=specs.txt -- README.md",
    "git restore --pathspec-from-file=- README.md",
    "git restore --pathspec-fr=specs.txt README.md",
    "git checkout --pathspec-from-file=specs.txt --pathspec-file-nul",
    "git checkout --pathspec-f=specs.txt",
    "git restore --pathspec-fro specs.txt README.md",
    "git --work-t={root} checkout -- README.md",
    'cd "$D/.." && git checkout -- README.md',
    "cd - && git checkout -- events",
    "cd && git restore README.md",
    "pushd $D && git restore README.md",
    # a forced branch switch discards the tree whatever it names
    "git checkout -f",
    "git checkout -f main",
    "git checkout -qf main",
    "git switch -f main",
    "git switch --discard-changes main",
    # `git clean` keeps its own, wider rule: nothing under `.ddflow`
    "git clean -fd -- .ddflow/local",
    "git -C docs clean -fd -- a.md",
]


@pytest.mark.parametrize("cmd", REFUSED)
def test_discard_that_can_reach_the_log_is_still_refused(repo, cmd):
    line = cmd.format(
        wt=repo.parent / "wt", root=repo, parent=repo.parent, link=repo.parent / "link"
    )
    r = _check(line, repo)
    assert r is not None, line
    assert r.data_aware, line
    assert "commit the event log first" in r.message()


@pytest.mark.parametrize("cmd", ["git reset --hard", "git checkout --force main"])
def test_reset_hard_and_force_stay_refused_by_the_static_list(repo, cmd):
    r = _check(cmd, repo)
    assert r is not None and "forbidden_commands" in r.message()


def test_a_discard_aimed_at_the_primary_from_a_worktree_is_refused(repo):
    """The checkouts judged are those the line works in, not only the hook's cwd: from a linked
    worktree, a discard that names the primary's log is the primary's loss."""
    wt = repo.parent / "wt"
    for cmd in (
        f"git -C {repo} restore .ddflow/events/shard.jsonl",
        f"git -C {repo} checkout -- .",
        f"cd {repo} && git checkout -- .",
        f"cd {repo} && git restore .ddflow/events",
    ):
        r = _check(cmd, wt)
        assert r is not None and r.data_aware, cmd
    # where git runs is not on the line: it may be this repository's primary
    for cmd in (
        'git -C "$D" checkout -- .',
        'cd "$D" && git checkout -- .',
        "git -C $D restore x",
        'cd "$D/.." && git checkout -- .ddflow/events/shard.jsonl',
        f"git --work-tree={repo} checkout -- .ddflow/events/shard.jsonl",
    ):
        r = _check(cmd, wt)
        assert r is not None and r.data_aware, cmd
    # the same line naming a path outside the log, or the worktree's own tree, passes
    assert _check(f"git -C {repo} checkout -- README.md", wt) is None
    assert _check(f"cd {repo} && git restore docs/a.md", wt) is None
    assert _check("git checkout -- .", wt) is None
    assert _check(f"git -C {wt} checkout -- .", wt) is None


def test_refusal_names_the_way_past_a_live_sessions_dirty_shard(repo):
    """A live session's own shard is dirty again at every check, so 'commit the shards' alone
    is a remedy it cannot meet: the refusal also says that naming the paths passes."""
    r = _check("git checkout -- .", repo)
    assert r is not None
    assert "name the paths" in r.message()


def test_a_branch_switch_and_a_clean_log_are_left_alone(repo, tmp_path):
    assert _check("git checkout -b other", repo) is None
    assert _check("git checkout main", repo) is None
    # a linked worktree is not the primary checkout: the guard holds back there
    assert _check("git restore .", repo.parent / "wt") is None
    # with every shard committed nothing is refused
    clean = tmp_path / "clean"
    clean.mkdir()
    subprocess.run(["git", "init", "-q", str(clean)], check=True)
    (clean / ".ddflow" / "events").mkdir(parents=True)
    (clean / ".ddflow" / "events" / "s.jsonl").write_text("{}\n")
    _git(clean, "add", "-A")
    _git(clean, "commit", "-q", "-m", "seed")
    assert _check("git checkout -- .", clean) is None
    assert _check("git checkout -- .ddflow/events", clean) is None
