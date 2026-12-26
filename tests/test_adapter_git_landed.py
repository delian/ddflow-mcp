"""What git knows of landed commits (`adapters.git_landed`), on a real temporary repository."""

from __future__ import annotations

from pathlib import Path

from ddflow.adapters import git as G
from ddflow.adapters import git_landed as GL
from ddflow.adapters.fakes.git import TempRepo

WHO = ("-c", "user.name=t", "-c", "user.email=t@example.invalid")


def _head(t) -> str:
    return G.run(t.path, "rev-parse", "HEAD", check=True).out


def _revert(t, sha: str, date: str) -> str:
    G.run(t.path, *WHO, "revert", "--no-edit", sha, env={"GIT_COMMITTER_DATE": date}, check=True)
    return _head(t)


def test_a_restored_commit_is_not_reverted_whatever_the_clocks_said():
    t = TempRepo()
    t.write("a.txt", "a\n")
    t.commit("a")
    sha = _head(t)
    revert = _revert(t, sha, "2030-01-02T00:00:00Z")
    assert sha in GL.reverted_on(t.path, "HEAD")
    _revert(t, revert, "2001-01-02T00:00:00Z")  # the restoring commit's clock ran behind
    assert sha not in GL.reverted_on(t.path, "HEAD")


def test_every_name_comes_back_as_it_is():
    t = TempRepo()
    names = ["plain.py", "end\n", "\nstart", "sp ace \u00e9.md", "a\x01b.py", "\x01" + "a" * 40]
    for name in names:
        Path(t.path, name).write_text("x")
    G.run(t.path, "add", "-A", check=True)
    G.run(t.path, *WHO, "commit", "-q", "-m", "names", check=True)
    sha = _head(t)
    assert sorted(GL.commits(t.path, [sha])[sha].files) == sorted(names)
    assert set(names) <= set(GL.files_at(t.path, "HEAD"))


def test_an_unknown_commit_is_left_out_and_a_failure_is_a_reason():
    t = TempRepo()
    t.write("a.txt", "a\n")
    t.commit("a")
    sha = _head(t)
    assert set(GL.commits(t.path, [sha, "0" * 39 + "1"])) == {sha}
    assert GL.commits(t.path, ["0" * 39 + "1"]) == {}
    assert isinstance(GL.reverted_on(t.path, "no-such-branch"), str)
    assert GL.files_at(t.path, "no-such-branch") is None
