"""``ddflow version cut --changelog`` (B-export-version-cut): the new version's section is
written through the changelog export as part of the cut, on a real git repo."""

from __future__ import annotations

import json
import re
import subprocess
import tomllib
from pathlib import Path

import pytest
from conftest import run_cli
from fakeforge import STATE_ENV, Forge, install
from helpers import git as _git

from ddflow.infra import worktree as W
from ddflow.infra.log import EventLog

REMOTE_URL = "https://example.com/acme/proj"


def _commit(repo: Path, name: str, msg: str) -> str:
    (repo / name).write_text(name)
    _git(repo, "add", name)
    _git(repo, "commit", "-qm", msg)
    return _git(repo, "rev-parse", "HEAD")


def _done(repo: Path, item: str, title: str, sha: str) -> None:
    log = EventLog(repo, "tester")
    log.append("task.added", item, {"title": title, "kind": "task", "tags": []})
    log.append("item.completed", item, {"sha": sha})


def _set_enforce(repo: Path, **values: str) -> None:
    """Set fixture-only enforcement policy without invoking the config approval guard."""
    path = repo / ".ddflow" / "config.toml"
    text = path.read_text()
    lines = text.splitlines()
    section = next(
        (
            index
            for index, line in enumerate(lines)
            if re.match(r"^\s*\[enforce\]\s*(?:#.*)?$", line)
        ),
        None,
    )
    if section is None:
        lines.extend(["", "[enforce]", *[f'{key} = "{value}"' for key, value in values.items()]])
    else:
        end = next(
            (
                index
                for index in range(section + 1, len(lines))
                if re.match(r"^\s*\[(?:\[[^]]+\]|[^]]+)\]\s*(?:#.*)?$", lines[index])
            ),
            len(lines),
        )
        for key, value in values.items():
            key_pattern_compact = re.compile(rf"^\s*{re.escape(key)}\s*=")
            for index in range(section + 1, end):
                if key_pattern_compact.match(lines[index]):
                    lines[index] = f'{key} = "{value}"'
                    break
            else:
                lines.insert(end, f'{key} = "{value}"')
                end += 1
    path.write_text("\n".join(lines).rstrip() + "\n")


@pytest.fixture
def proj(repo):
    """main: baseline v1.0.0, then two done tasks (one feat, one fix) not yet released."""
    run_cli(repo, "init")
    _git(repo, "remote", "add", "origin", REMOTE_URL + ".git")
    _git(repo, "add", ".ddflow")
    _git(repo, "commit", "-qm", "chore: adopt ddflow")
    _git(repo, "tag", "-a", "v1.0.0", "-m", "v1.0.0")
    _done(repo, "T1", "Shiny new thing. More words.", _commit(repo, "a.py", "feat: shiny"))
    _done(repo, "T2", "Repair the thing", _commit(repo, "b.py", "fix: repair"))
    return repo


def _cut(repo: Path, *extra: str):
    return run_cli(repo, "--json", "version", "cut", "--version", "1.1.0", *extra)


def test_cut_with_changelog_moves_unreleased_into_the_new_section(proj):
    repo = proj
    code, out, err = _cut(repo, "--changelog")
    assert code == 0, err + out
    assert json.loads(out)["changelog"] == "CHANGELOG.md"
    text = _git(repo, "show", "v1.1.0:CHANGELOG.md")  # in the commit the tag names
    assert re.search(r"^## \[1\.1\.0\] - \d{4}-\d\d-\d\d$", text, re.M), text
    section = text.split("## [1.1.0]")[1]
    assert "- Shiny new thing" in section and "- Repair the thing" in section
    unreleased = text.split("## [Unreleased]")[1].split("## [1.1.0]")[0]
    assert "- " not in unreleased, "Unreleased must be empty after the cut"
    assert f"[1.1.0]: {REMOTE_URL}/compare/v1.0.0...v1.1.0" in text
    assert f"[Unreleased]: {REMOTE_URL}/compare/v1.1.0...HEAD" in text
    assert _git(repo, "status", "--porcelain", "--untracked-files=no") == ""
    assert (repo / "CHANGELOG.md").read_text().strip() == text, (
        "the checkout holds what the tag has"
    )
    assert "Shiny new thing" in _git(repo, "tag", "-l", "-n9", "v1.1.0"), "tag notes = the slice"
    assert _git(repo, "tag", "-l") == "v1.0.0\nv1.1.0", "the temporary render tag is gone"
    code, out, err = run_cli(repo, "export", "changelog", "--check")
    assert code == 0, f"the written file is not what export would write now: {out}{err}"


def test_without_the_flag_nothing_is_written(proj):
    repo = proj
    code, _out, err = _cut(repo)
    assert code == 0, err
    assert not (repo / "CHANGELOG.md").exists()
    assert _git(repo, "ls-tree", "-r", "--name-only", "v1.1.0").count("CHANGELOG.md") == 0
    assert _git(repo, "log", "-1", "--format=%s") == "fix: repair"


def test_dry_run_with_changelog_writes_nothing(proj):
    repo = proj
    code, out, err = _cut(repo, "--changelog", "--dry-run")
    assert code == 0, err
    assert "would write CHANGELOG.md" in out
    assert not (repo / "CHANGELOG.md").exists()
    assert _git(repo, "tag", "-l") == "v1.0.0"


def test_dry_run_refuses_what_the_real_cut_refuses(proj):
    repo = proj
    (repo / "CHANGELOG.md").write_text("# my own file\n")
    _git(repo, "add", "CHANGELOG.md")
    _git(repo, "commit", "-qm", "docs: own changelog")
    code, out, err = _cut(repo, "--changelog", "--dry-run")
    assert code == 3, out + err
    assert (repo / "CHANGELOG.md").read_text() == "# my own file\n"


def test_a_hand_edited_changelog_is_refused_without_force(proj):
    repo = proj
    assert _cut(repo, "--changelog")[0] == 0
    path = repo / "CHANGELOG.md"
    path.write_text(path.read_text() + "\nA hand-written note.\n")
    _git(repo, "commit", "-qam", "docs: note")
    _done(repo, "T3", "Third change", _commit(repo, "c.py", "feat: third"))
    code, out, err = run_cli(repo, "--json", "version", "cut", "--version", "1.2.0", "--changelog")
    assert code == 3, out + err
    assert "edited by hand" in out + err
    assert _git(repo, "tag", "-l") == "v1.0.0\nv1.1.0", "a refused cut must not tag"
    code, out, err = run_cli(
        repo, "--json", "version", "cut", "--version", "1.2.0", "--changelog", "--force"
    )
    assert code == 0, out + err
    assert "A hand-written note." not in _git(repo, "show", "v1.2.0:CHANGELOG.md")


def test_uncommitted_edits_to_the_changelog_are_not_swept_into_the_cut(proj):
    repo = proj
    (repo / "CHANGELOG.md").write_text("mine\n")
    code, out, err = _cut(repo, "--changelog")
    assert code == 3 and "uncommitted" in out + err
    assert (repo / "CHANGELOG.md").read_text() == "mine\n"


def test_region_mode_moves_unreleased_below_the_markers(proj):
    repo = proj
    with (repo / ".ddflow" / "config.toml").open("a") as fh:
        fh.write('\n[export.changelog]\nmode = "region"\n')
    from ddflow.services.export import write

    old = (
        "# Changelog\n\nIntro by hand.\n\n"
        + write.region_text("changelog", "## [Unreleased]\n")
        + "\n## [1.0.0] - 2026-01-01\n\n- First.\n\n"
        + f"[Unreleased]: {REMOTE_URL}/compare/v1.0.0...HEAD\n"
    )
    (repo / "CHANGELOG.md").write_text(old)
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "docs: changelog")
    code, out, err = _cut(repo, "--changelog")
    assert code == 0, out + err
    text = _git(repo, "show", "v1.1.0:CHANGELOG.md")
    assert text.startswith("# Changelog\n\nIntro by hand.\n"), "text outside the region is kept"
    assert text.index("## [Unreleased]") < text.index("## [1.1.0]") < text.index("## [1.0.0]")
    assert "- Shiny new thing" in text.split("## [1.1.0]")[1].split("## [1.0.0]")[0]
    assert "- First." in text
    assert f"[Unreleased]: {REMOTE_URL}/compare/v1.1.0...HEAD" in text
    assert f"[1.1.0]: {REMOTE_URL}/compare/v1.0.0...v1.1.0" in text


def test_region_mode_does_not_duplicate_a_section_on_a_rerun(proj):
    repo = proj
    with (repo / ".ddflow" / "config.toml").open("a") as fh:
        fh.write('\n[export.changelog]\nmode = "region"\n')
    from ddflow.services.export import write

    (repo / "CHANGELOG.md").write_text(
        "# Changelog\n\n"
        + write.region_text("changelog", "## [Unreleased]\n")
        + "\n## [1.1.0] - 2026-01-01\n\n- Already here.\n"
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "docs: changelog")
    code, out, err = _cut(repo, "--changelog")
    assert code == 3 and "already has a section for 1.1.0" in out + err
    assert _git(repo, "tag", "-l") == "v1.0.0"


def test_a_git_failure_is_exit_2_and_leaves_no_tag(proj, monkeypatch):
    from ddflow.api import flow as A
    from ddflow.services import changelog_cut as CC

    real = CC._git

    def broken(repo, *args):
        if args and args[0] == "tag":
            return W.GitResult(1, "", "boom")
        return real(repo, *args)

    monkeypatch.setattr(CC, "_git", broken)
    out = A.version_cut(proj, version="1.1.0", changelog=True, agent="tester")
    assert out.exit == 2, out
    assert _git(proj, "tag", "-l") == "v1.0.0"
    assert not (proj / "CHANGELOG.md").exists()


def test_changelog_in_append_mode_is_refused(proj):
    repo = proj
    with (repo / ".ddflow" / "config.toml").open("a") as fh:
        fh.write('\n[export.changelog]\nmode = "append"\n')
    code, out, err = _cut(repo, "--changelog")
    assert code == 3 and "append" in out + err


# -- pull requests: the file travels in the release request -------------------------------


@pytest.fixture
def gitflow_pr(repo, tmp_path, monkeypatch):
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(remote)], check=True)
    _git(repo, "remote", "add", "origin", str(remote))
    run_cli(repo, "init")
    with (repo / ".ddflow" / "config.toml").open("a") as fh:
        fh.write('\n[flow]\nmodel = "gitflow"\nintegration = "pr"\nforge = "github"\n')
    _git(repo, "add", ".ddflow")
    _git(repo, "commit", "-qm", "chore: adopt ddflow")
    _git(repo, "tag", "-a", "v1.0.0", "-m", "v1.0.0")
    _git(repo, "branch", "develop")
    _git(repo, "checkout", "-q", "develop")
    _git(repo, "push", "-q", "origin", "main", "develop", "v1.0.0")
    bindir, state = install(tmp_path, remote)
    monkeypatch.setenv("PATH", f"{bindir}:{Path('/usr/bin')}:{Path('/bin')}")
    monkeypatch.setenv(STATE_ENV, str(state))
    return repo, Forge(state), remote


def _bare_git(remote: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "--git-dir", str(remote), *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def test_pr_mode_carries_the_changelog_in_the_release_request(gitflow_pr):
    repo, forge, remote = gitflow_pr
    _done(repo, "T1", "Shiny new thing", _commit(repo, "a.py", "feat: shiny"))
    _git(repo, "push", "-q", "origin", "develop")
    code, out, err = _cut(repo, "--changelog")
    assert code == 0, out + err
    head = _bare_git(remote, "show", "release/1.1.0:CHANGELOG.md")
    assert "## [1.1.0]" in head and "- Shiny new thing" in head
    assert "Shiny new thing" in forge.pr(1)["body"], "the request body is the version's section"
    assert _git(repo, "tag", "-l") == "v1.0.0", "the tag waits for the merged request"
    assert not (repo / "CHANGELOG.md").exists(), "develop's checkout is not touched"
    # without the flag, the release branch carries no changelog
    code, _o, _e = run_cli(repo, "--json", "version", "cut", "--version", "1.2.0")
    assert code == 0
    assert (
        subprocess.run(
            ["git", "--git-dir", str(remote), "cat-file", "-e", "release/1.2.0:CHANGELOG.md"],
            capture_output=True,
        ).returncode
        != 0
    )


def test_a_bump_that_fails_after_the_changelog_commit_says_the_changelog_commit_stays(proj):
    """The changelog commit cannot be rolled back (the branch may be checked out elsewhere),
    so a failed bump must name it and say how to remove it instead of claiming nothing was done."""
    repo = proj
    (repo / "pyproject.toml").write_text('[project]\nversion = "1.0.0"\n')
    _git(repo, "add", "pyproject.toml")
    _git(repo, "commit", "-qm", "chore: pyproject")
    with (repo / ".ddflow" / "config.toml").open("a") as fh:
        fh.write("\n[flow.version_files]\n'pyproject.toml' = '^version = \"([^\"]*)\"$'\n")
    _git(repo, "add", ".ddflow")
    _git(repo, "commit", "-qm", "chore: version files")
    hook = repo / ".git" / "hooks" / "pre-commit"
    hook.write_text(
        "#!/bin/sh\ngit diff --cached --name-only | grep -q '^pyproject.toml$' && exit 1\nexit 0\n"
    )
    hook.chmod(0o755)
    before = _git(repo, "rev-parse", "HEAD")
    code, out, err = _cut(repo, "--changelog")
    assert code != 0, (out, err)
    landed = _git(repo, "rev-parse", "HEAD")
    assert landed != before, "the changelog commit was made"
    text = out + err
    assert landed[:10] in text and "git revert" in text and "stays" in text, text
    assert 'version = "1.0.0"' in (repo / "pyproject.toml").read_text(), "the bump rolled back"
    assert _git(repo, "tag", "-l", "v1.1.0") == ""


@pytest.mark.parametrize("array_table", ["hooks", "reviewer"])
@pytest.mark.parametrize("hook_views", ["off", None], ids=["replacement", "insertion"])
def test_set_enforce_stays_inside_its_own_table_B38d1450f35(proj, array_table, hook_views):
    """An array-of-tables or plain table after [enforce] bounds BOTH write paths."""
    repo = proj
    config = repo / ".ddflow" / "config.toml"
    hook = ['name = "guard"', 'kind = "command"', 'command = "echo keep"']
    if hook_views is not None:
        hook.append(f'generated_views = "{hook_views}"')
    enforce = '[enforce]\ngenerated_views = "off"\n' if hook_views is not None else "[enforce]\n"
    config.write_text(
        enforce
        + "\n"
        + f"[[{array_table}]]\n"
        + "\n".join(hook)
        + "\n\n[session]\nbrief_max_tokens = 1200\n"
    )

    _set_enforce(repo, generated_views="block", commit_without_lease="off")
    data = tomllib.loads(config.read_text())

    assert data["enforce"]["generated_views"] == "block"
    assert data["enforce"]["commit_without_lease"] == "off"
    expected_hook = {"name": "guard", "kind": "command", "command": "echo keep"}
    if hook_views is not None:
        expected_hook["generated_views"] = hook_views
    assert data[array_table] == [expected_hook]
    assert data["session"] == {"brief_max_tokens": 1200}

    if array_table == "reviewer":
        _git(repo, "add", ".ddflow")
        _git(repo, "commit", "-qm", "chore: bound enforce table")
        assert run_cli(repo, "hooks", "install")[0] == 0
        code, out, err = _cut(repo, "--changelog")
        assert code == 0, out + err
        assert json.loads(out)["changelog"] == "CHANGELOG.md"
        assert "[1.1.0]" in _git(repo, "show", "v1.1.0:CHANGELOG.md")


def test_cut_with_changelog_commits_under_a_blocking_generated_views_policy(proj):
    """Ba41e4bb639: the hook compares a staged generated document with what `ddflow export`
    renders NOW. The cut renders the section with the new tag present for a moment and
    removes it before the commit, so the committed file never matched: with
    [enforce].generated_views = block the commit was refused as 'stale: the log moved'."""
    repo = proj
    _set_enforce(repo, generated_views="block", commit_without_lease="off")
    _git(repo, "add", ".ddflow")
    _git(repo, "commit", "-qm", "chore: block generated views")
    hcode, hout, herr = run_cli(repo, "hooks", "install")
    assert hcode == 0, hout + herr
    code, out, err = _cut(repo, "--changelog")
    assert code == 0, err + out
    assert json.loads(out)["changelog"] == "CHANGELOG.md"
    assert "[1.1.0]" in _git(repo, "show", "v1.1.0:CHANGELOG.md")
    assert run_cli(repo, "export", "changelog", "--check")[0] == 0


def test_a_real_release_tag_made_meanwhile_is_not_removed_with_the_temporary_one(proj):
    """The temporary tag is removed by compare-and-delete: it goes only while it still names
    the object made for the render, so a release tag that appears meanwhile survives."""
    from ddflow.services import changelog_cut as CC

    repo = proj
    sha = _git(repo, "rev-parse", "HEAD")
    with CC._render_tag(repo, "v9.9.9", sha):
        _git(repo, "tag", "-f", "-a", "v9.9.9", "-m", "the real one", sha)  # replaced meanwhile
    assert _git(repo, "tag", "-l", "v9.9.9") == "v9.9.9"
    _git(repo, "tag", "-d", "v9.9.9")


def test_a_refused_commit_is_not_masked_by_the_cleanup(proj):
    """The caller's exception (exit 3 vocabulary) wins over a failure to remove the tag."""
    from ddflow.services import changelog_cut as CC

    repo = proj
    sha = _git(repo, "rev-parse", "HEAD")
    with pytest.raises(RuntimeError, match="refused") as caught:
        with CC._render_tag(repo, "v9.9.8", sha):
            _git(repo, "tag", "-d", "v9.9.8")  # the cleanup will find nothing to remove
            raise RuntimeError("refused")
    assert caught.value is not None


def test_gitflow_cut_commits_the_changelog_under_a_blocking_generated_views_policy(gitflow_pr):
    """The scratch-worktree path: the tag is made in the repo, the commit happens in another
    worktree of it, and the hook there must see the tag."""
    repo, _forge, remote = gitflow_pr
    _set_enforce(repo, generated_views="block", commit_without_lease="off")
    _git(repo, "add", ".ddflow")
    _git(repo, "commit", "-qm", "chore: block generated views")
    assert run_cli(repo, "hooks", "install")[0] == 0
    _done(repo, "T1", "Shiny new thing", _commit(repo, "a.py", "feat: shiny"))
    _git(repo, "push", "-q", "origin", "develop")
    code, out, err = _cut(repo, "--changelog")
    assert code == 0, out + err
    assert "## [1.1.0]" in _bare_git(remote, "show", "release/1.1.0:CHANGELOG.md")


def test_a_tag_already_gone_is_not_an_error_on_the_normal_path(proj):
    from ddflow.services import changelog_cut as CC

    repo = proj
    sha = _git(repo, "rev-parse", "HEAD")
    with CC._render_tag(repo, "v9.9.7", sha):
        _git(repo, "tag", "-d", "v9.9.7")
    assert _git(repo, "tag", "-l", "v9.9.7") == ""


def test_an_unavailable_git_in_the_cleanup_does_not_replace_the_callers_error(proj, monkeypatch):
    """Exit-code vocabulary: a refused commit stays 'refused' even if git then times out."""
    from ddflow.services import changelog_cut as CC
    from ddflow.services.export.query import EXIT_UNAVAILABLE, ExportError

    repo = proj
    sha = _git(repo, "rev-parse", "HEAD")
    real = CC._git
    state = {"inside": False}

    def flaky(r, *args):
        if state["inside"] and args[0] in ("rev-parse", "update-ref"):
            raise ExportError("could not run git: timeout", EXIT_UNAVAILABLE)
        return real(r, *args)

    monkeypatch.setattr(CC, "_git", flaky)
    with pytest.raises(RuntimeError, match="refused"):
        with CC._render_tag(repo, "v9.9.6", sha):
            state["inside"] = True
            raise RuntimeError("refused")
    monkeypatch.setattr(CC, "_git", real)
    _git(repo, "tag", "-d", "v9.9.6")


def test_a_git_failure_that_is_not_absence_is_not_taken_for_a_removed_tag(proj, monkeypatch):
    from ddflow.infra.git import GitResult
    from ddflow.services import changelog_cut as CC

    real = CC._git

    def broken(r, *args):
        if args[0] == "rev-parse" and "refs/tags/v9.9.5" in args[-1]:
            return GitResult(128, "", "fatal: not a git repository")
        return real(r, *args)

    repo = proj
    sha = _git(repo, "rev-parse", "HEAD")
    monkeypatch.setattr(CC, "_git", real)
    with pytest.raises(CC.ExportError, match=r"could not tell whether v9\.9\.5"):
        with CC._render_tag(repo, "v9.9.5", sha):
            monkeypatch.setattr(CC, "_git", broken)
    monkeypatch.setattr(CC, "_git", real)
    _git(repo, "tag", "-d", "v9.9.5")
