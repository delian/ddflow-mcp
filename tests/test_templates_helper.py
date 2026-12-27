"""`_templates.installed_project`: a project with ddflow installed is built once per worker and
copied per test (TS-prepared-project). A copy is the test's own and reads like a fresh build.

GOVERNS: tests/_templates.py
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import _templates as T
import pytest
from _cli_helpers import count_starts, run_cli, run_setup

STEPS = (
    ["task", "add", "T1", "--title", "one"],
    ["bug", "found", "--summary", "broken", "--no-task"],
)


def _dirty(repo: Path) -> list[str]:
    """What git says changed, outside the event shards."""
    status = subprocess.run(
        ["git", "-C", str(repo), "status", "--porcelain", "-z", "--no-renames"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    paths = (record[3:] for record in status.split("\0") if record)
    return sorted(p for p in paths if not p.startswith(".ddflow/events/"))


def _facts(repo: Path) -> dict:
    """What a project says about itself, without ids, times and paths."""
    code, out, err = run_cli(repo, "list", "task", "--all", "--json")
    assert code == 0, out + err
    tasks = [(r["id"], r["title"], r["state"]) for r in json.loads(out)["rows"]]
    code, out, err = run_cli(repo, "doctor", "--json")
    events = []
    for shard in sorted((repo / ".ddflow" / "events").glob("*.jsonl")):
        events += [json.loads(line)["kind"] for line in shard.read_text().splitlines()]
    return {"tasks": tasks, "doctor": code, "events": sorted(events), "dirty": _dirty(repo)}


def test_a_copy_reads_like_a_fresh_build(tmp_path, repo):
    T.installed_project(repo, *STEPS)
    fresh = tmp_path / "fresh"
    T.new_git_repo(fresh)
    run_setup(fresh, ["init"], *STEPS)
    T.commit_all(fresh, "installed")
    assert _facts(repo) == _facts(fresh)


def test_one_build_serves_every_copy_and_each_copy_is_its_own(tmp_path, monkeypatch):
    said = count_starts(monkeypatch)
    T.forget()
    a, b = tmp_path / "a", tmp_path / "b"
    T.installed_project(a, *STEPS)
    T.installed_project(b, *STEPS)
    assert len(said) == 1, said  # one setup process, not one a copy
    run_setup(a, ["task", "add", "T2", "--title", "only in a"])
    T.installed_project(tmp_path / "c", *STEPS)
    for other in (b, tmp_path / "c"):
        assert "only in a" not in run_cli(other, "list", "task", "--all")[1]
    assert str(T.built(*STEPS)) not in (a / ".git" / "config").read_text()


def test_a_different_environment_gets_its_own_build(tmp_path, monkeypatch):
    T.forget()
    T.installed_project(tmp_path / "a", *STEPS)
    said = count_starts(monkeypatch)
    monkeypatch.setenv("DDFLOW_BRIEF_MAX_TOKENS", "999")
    T.installed_project(tmp_path / "b", *STEPS)
    assert len(said) == 1, said


def test_a_path_of_the_template_left_in_a_copy_fails_it(tmp_path):
    T.forget()
    T.installed_project(tmp_path / "a", *STEPS)
    template = T.built(*STEPS)
    (template / "planted.bin").write_bytes(b"\0here: " + str(template).encode() + b"\0")
    try:
        with pytest.raises(AssertionError, match=r"planted\.bin"):
            T.installed_project(tmp_path / "b", *STEPS)
    finally:
        (template / "planted.bin").unlink()
        shutil.rmtree(tmp_path / "b", ignore_errors=True)


def test_a_failing_step_is_a_failing_build(tmp_path):
    T.forget()
    with pytest.raises(AssertionError, match="no-such-verb"):
        T.installed_project(tmp_path / "a", ["no-such-verb"])
    assert not (tmp_path / "a").exists()


@pytest.mark.parametrize("name", ["GIT_AUTHOR_NAME", "GIT_TEMPLATE_DIR", "HOME", "TZ"])
def test_a_setting_git_reads_gets_its_own_build(tmp_path, monkeypatch, name):
    T.forget()
    T.installed_project(tmp_path / "a", *STEPS)
    said = count_starts(monkeypatch)
    (tmp_path / "other").mkdir()
    monkeypatch.setenv(name, str(tmp_path / "other"))
    T.installed_project(tmp_path / "b", *STEPS)
    assert len(said) == 1, f"{name} was served another environment's build: {said}"


@pytest.mark.parametrize(
    ("name", "target"),
    [
        ("loop", "README.md"),
        ("loop", "loop"),
        ("loop", "/etc/hostname"),
        # A name the copy deletes as derived: it is still a link in the template.
        (".ddflow/index.db-link", "/etc/hostname"),
    ],
)
def test_a_link_in_a_template_is_refused(tmp_path, name, target):
    """A copy keeps a link's target, which may reach back into the template; `init` and CLI
    steps make none, so none is followed or rewritten."""
    T.forget()
    T.installed_project(tmp_path / "a", *STEPS)
    template = T.built(*STEPS)
    (template / name).symlink_to(template / target if target == "README.md" else target)
    try:
        with pytest.raises(AssertionError, match="a link in a template"):
            T.installed_project(tmp_path / "b", *STEPS)
        assert not (tmp_path / "b").exists()
    finally:
        (template / name).unlink()


def test_a_worktree_outside_the_template_is_refused(tmp_path):
    """Only the template's folder is copied: a worktree beside it would stay shared."""
    T.forget()
    T.installed_project(tmp_path / "a", *STEPS)
    template = T.built(*STEPS)
    outside = tmp_path / "outside"
    git = ["git", "-C", str(template), "worktree"]
    subprocess.run([*git, "add", "-q", "-b", "side", str(outside)], check=True)
    try:
        with pytest.raises(AssertionError, match="outside the template"):
            T.installed_project(tmp_path / "b", *STEPS)
    finally:
        subprocess.run([*git, "remove", "--force", str(outside)], check=True)


@pytest.mark.parametrize("shape", ["a nested repository's worktree", "a repository kept outside"])
def test_git_state_outside_the_template_is_refused_at_any_depth(tmp_path, shape):
    T.forget()
    T.installed_project(tmp_path / "a", *STEPS)
    template = T.built(*STEPS)
    nested, outside = template / "nested", tmp_path / "outside"
    if shape == "a repository kept outside":
        subprocess.run(
            ["git", "init", "-q", f"--separate-git-dir={outside}", str(nested)], check=True
        )
    else:
        T.new_git_repo(nested)
        git = ["git", "-C", str(nested), "worktree", "add", "-q", "-b", "side", str(outside)]
        subprocess.run(git, check=True)
    try:
        with pytest.raises(AssertionError, match="outside the template"):
            T.installed_project(tmp_path / "b", *STEPS)
    finally:
        shutil.rmtree(nested)
        shutil.rmtree(outside)


def test_a_renamed_event_shard_still_counts_as_a_change(repo):
    T.installed_project(repo, *STEPS)
    shard = next((repo / ".ddflow" / "events").glob("*.jsonl")).relative_to(repo)
    subprocess.run(["git", "-C", str(repo), "mv", str(shard), "moved.txt"], check=True)
    assert _dirty(repo) == ["moved.txt"]


def test_history_inside_a_worktree_is_not_rewritten_either(tmp_path):
    T.forget()
    T.installed_project(tmp_path / "a", *STEPS)
    shard = Path(".ddflow") / "worktrees" / "x" / ".ddflow" / "events" / "planted.jsonl"
    template = T.built(*STEPS)
    (template / shard).parent.mkdir(parents=True)
    (template / shard).write_text(f"{template}\n")
    try:
        T.installed_project(tmp_path / "b", *STEPS)
        assert (tmp_path / "b" / shard).read_text() == f"{template}\n"
    finally:
        shutil.rmtree(template / ".ddflow" / "worktrees" / "x")


def test_a_first_build_needs_no_existing_grandparent(tmp_path):
    T.forget()
    dest = tmp_path / "missing" / "nested" / "repo"
    T.installed_project(dest, *STEPS)
    assert (dest / ".ddflow").is_dir()


def test_a_forgotten_build_is_never_built_over(tmp_path):
    T.forget()
    T.installed_project(tmp_path / "a", *STEPS)
    first = T.built(*STEPS)
    (first / "left-over").write_text("x")
    T.forget()
    T.installed_project(tmp_path / "b", *STEPS)
    assert T.built(*STEPS) != first and not (tmp_path / "b" / "left-over").exists()


def test_a_recipe_with_a_worktree_leaves_the_template_alone(tmp_path):
    """A claimed item has a linked worktree, whose two git files name each other by path."""
    T.forget()
    steps = (["task", "add", "T1", "--title", "one", "--globs", "a.txt"], ["claim", "T1"])
    T.installed_project(tmp_path / "a", *steps)
    template = T.built(*steps)
    link = Path(".ddflow") / "worktrees" / "T1" / ".git"
    for name in ("a", "b"):
        if name == "b":
            T.installed_project(tmp_path / "b", *steps)
        copy = tmp_path / name
        assert (template / link).read_text().count(f"{template}/.git/") == 1
        assert f"{copy}/.git/" in (copy / link).read_text()
        common = subprocess.run(
            ["git", "-C", str(copy / link.parent), "rev-parse", "--git-common-dir"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        assert Path(common) == copy / ".git"
