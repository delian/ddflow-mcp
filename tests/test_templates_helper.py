"""`_templates.installed_project`: a project with ddflow installed is built once per worker and
copied per test (TS-prepared-project). A copy is the test's own and reads like a fresh build.

GOVERNS: tests/_templates.py
"""

from __future__ import annotations

import json
import os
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


def _facts(repo: Path) -> dict:
    """What a project says about itself, without ids, times and paths."""
    code, out, err = run_cli(repo, "list", "task", "--all", "--json")
    assert code == 0, out + err
    tasks = [(r["id"], r["title"], r["state"]) for r in json.loads(out)["rows"]]
    code, out, err = run_cli(repo, "doctor", "--json")
    events = []
    for shard in sorted((repo / ".ddflow" / "events").glob("*.jsonl")):
        events += [json.loads(line)["kind"] for line in shard.read_text().splitlines()]
    status = subprocess.run(
        ["git", "-C", str(repo), "status", "--porcelain"], capture_output=True, text=True
    ).stdout
    dirty = sorted(line.split()[-1] for line in status.splitlines() if "events" not in line)
    return {"tasks": tasks, "doctor": code, "events": sorted(events), "dirty": dirty}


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


@pytest.mark.parametrize("name", ["GIT_AUTHOR_NAME", "GIT_TEMPLATE_DIR", "HOME"])
def test_a_setting_git_reads_gets_its_own_build(tmp_path, monkeypatch, name):
    T.forget()
    T.installed_project(tmp_path / "a", *STEPS)
    said = count_starts(monkeypatch)
    (tmp_path / "other").mkdir()
    monkeypatch.setenv(name, str(tmp_path / "other"))
    T.installed_project(tmp_path / "b", *STEPS)
    assert len(said) == 1, f"{name} was served another environment's build: {said}"


def test_a_link_into_the_template_points_into_the_copy(tmp_path):
    T.forget()
    T.installed_project(tmp_path / "a", *STEPS)
    template = T.built(*STEPS)
    (template / "link").symlink_to(template / "README.md")
    try:
        T.installed_project(tmp_path / "b", *STEPS)
        assert (tmp_path / "b" / "link").resolve() == (tmp_path / "b" / "README.md").resolve()
    finally:
        (template / "link").unlink()


def test_a_forgotten_build_is_never_built_over(tmp_path):
    T.forget()
    T.installed_project(tmp_path / "a", *STEPS)
    first = T.built(*STEPS)
    (first / "left-over").write_text("x")
    T.forget()
    T.installed_project(tmp_path / "b", *STEPS)
    assert T.built(*STEPS) != first and not (tmp_path / "b" / "left-over").exists()


def test_a_link_is_judged_as_a_path_not_as_text(tmp_path):
    """A sibling that merely starts with the template's name is left alone; a `./` spelling of a
    path inside it is repointed."""
    T.forget()
    T.installed_project(tmp_path / "a", *STEPS)
    template = T.built(*STEPS)
    sibling = template.parent / f"{template.name}-backup"
    sibling.mkdir()
    (template / "outside").symlink_to(sibling / "f")
    (template / "spelled").symlink_to(f"{template.parent}/./{template.name}/README.md")
    try:
        T.installed_project(tmp_path / "b", *STEPS)
        assert os.readlink(tmp_path / "b" / "outside") == str(sibling / "f")
        assert os.readlink(tmp_path / "b" / "spelled") == str(tmp_path / "b" / "README.md")
    finally:
        (template / "outside").unlink()
        (template / "spelled").unlink()


def test_a_link_is_followed_as_the_filesystem_follows_it(tmp_path):
    """`..` after a link goes where the link went, not where the text says."""
    T.forget()
    T.installed_project(tmp_path / "a", *STEPS)
    template = T.built(*STEPS)
    outside = tmp_path / "outside" / "inner"
    outside.mkdir(parents=True)
    (outside.parent / "f").write_text("external")
    (template / "sub" / "dir").mkdir(parents=True)
    links = {
        "jump": template / "sub" / "dir",  # inside: `jump/../..` is the template
        "escape": f"{template}/jump/../../README.md",
        "away": outside,  # outside: `away/..` is not the template
        "victim": f"{template}/away/../f",
    }
    for name, target in links.items():
        (template / name).symlink_to(target)
    try:
        b = tmp_path / "b"
        T.installed_project(b, *STEPS)
        assert (b / "escape").resolve() == (b / "README.md").resolve()
        assert (b / "victim").resolve() == outside.parent / "f"
    finally:
        for name in links:
            (template / name).unlink()
        shutil.rmtree(template / "sub")


def test_a_link_loop_is_left_as_it_is_and_a_relative_destination_works(tmp_path, monkeypatch):
    T.forget()
    T.installed_project(tmp_path / "a", *STEPS)
    template = T.built(*STEPS)
    (template / "loop").symlink_to("loop")
    (template / "link").symlink_to(template / "README.md")
    try:
        monkeypatch.chdir(tmp_path)
        T.installed_project(Path("b"), *STEPS)
        assert os.readlink(tmp_path / "b" / "loop") == "loop"
        assert (tmp_path / "b" / "link").resolve() == (tmp_path / "b" / "README.md").resolve()
    finally:
        (template / "loop").unlink()
        (template / "link").unlink()


def test_a_loop_that_names_the_template_fails_the_copy(tmp_path):
    T.forget()
    T.installed_project(tmp_path / "a", *STEPS)
    template = T.built(*STEPS)
    (template / "loop").symlink_to(template / "loop")
    try:
        with pytest.raises(AssertionError, match="loop"):
            T.installed_project(tmp_path / "b", *STEPS)
    finally:
        (template / "loop").unlink()
