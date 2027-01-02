"""B9fb87286df: `ddflow merge` was refused over files of the checkout that said exactly what the branch brought,
and the lane had no way on: the commit guard refuses a commit there, and nothing may be stashed or thrown away."""

from __future__ import annotations

from pathlib import Path

import pytest
from test_merge_ignored_files import _merge, _state
from test_sync_command import _claimed, _git, _land

from ddflow.infra.worktree import _inway as SAME

NEW = "one\ntwo, and the operator's line\nthree\n"


@pytest.fixture
def both(repo) -> tuple[Path, Path]:
    """The branch changes a file and adds one; main has moved elsewhere."""
    _land(repo, "doc.md", "one\ntwo\nthree\n")
    _land(repo, "gone.md", "old\n")
    wt = _claimed(repo)
    _land(wt, "doc.md", NEW)
    _land(wt, "rules/new.toml", "id = 1\n")
    _land(repo, "elsewhere.txt", "main moves\n")
    return repo, wt


def _same(repo: Path) -> None:
    (repo / "doc.md").write_text(NEW)
    (repo / "rules").mkdir(exist_ok=True)
    (repo / "rules/new.toml").write_text("id = 1\n")


def _left(repo: Path) -> list[str]:
    home = repo / ".git" / SAME.FOLDER
    return [str(p) for p in home.rglob("*") if p.is_file()] if home.exists() else []


@pytest.mark.parametrize("staged", [False, True], ids=["not staged", "staged"])
@pytest.mark.parametrize("strategy", ["no-ff", "squash"])
def test_files_that_say_what_the_branch_has_are_landed_over(both, strategy, staged):
    repo, wt = both
    _same(repo)
    if staged:
        _git(repo, "add", "doc.md", "rules/new.toml")
    r = _merge(repo, wt, strategy)
    assert r.ok, r.err
    assert "doc.md" in r.note and "rules/new.toml" in r.note
    assert (repo / "doc.md").read_text() == NEW
    assert _git(repo, "show", "HEAD:rules/new.toml") == "id = 1"
    assert not _git(repo, "status", "--porcelain", "--", "doc.md", "rules") and not _left(repo)


def test_a_linear_landing_does_it_too(repo):
    _land(repo, "doc.md", "one\ntwo\nthree\n")
    wt = _claimed(repo)
    _land(wt, "doc.md", NEW)
    (repo / "doc.md").write_text(NEW)
    r = _merge(repo, wt, "ff-only")
    assert r.ok and "doc.md" in r.note, r.err


def _another_text(repo):
    (repo / "doc.md").write_text(NEW + "and one more\n")


def _another_mode(repo):
    (repo / "doc.md").chmod(0o755)


def _another_staged(repo):
    (repo / "doc.md").write_text("staged, and nowhere else\n")
    _git(repo, "add", "doc.md")
    (repo / "doc.md").write_text(NEW)


def _another_new_file(repo):
    (repo / "rules/new.toml").write_text("id = 2\n")


@pytest.mark.parametrize(
    "differs", [_another_text, _another_mode, _another_staged, _another_new_file]
)
def test_one_file_that_differs_stops_it_untouched(both, differs):
    repo, wt = both
    _same(repo)
    differs(repo)
    before, index = _state(repo), _git(repo, "ls-files", "--stage")
    texts = [(repo / p).read_text() for p in ("doc.md", "rules/new.toml")]
    r = _merge(repo, wt)
    assert not r.ok and not r.attempted
    name = "rules/new.toml" if differs is _another_new_file else "doc.md"
    assert f"Not what the branch has there, or not as staged: {name}." in r.err
    assert "stash" not in r.err.split("Nothing was merged")[1]
    assert "Commit or move" not in r.err and "ddflow chore commit" in r.err
    assert _state(repo) == before and _git(repo, "ls-files", "--stage") == index
    assert [(repo / p).read_text() for p in ("doc.md", "rules/new.toml")] == texts


def test_another_change_out_of_the_way_stays_and_does_not_matter(both):
    repo, wt = both
    _same(repo)
    (repo / "gone.md").write_text("mine\n")
    assert _merge(repo, wt).ok
    assert (repo / "gone.md").read_text() == "mine\n"


@pytest.mark.parametrize("staged", [False, True], ids=["not staged", "staged"])
@pytest.mark.parametrize("dies", [None, OSError, KeyboardInterrupt])
def test_a_merge_that_then_fails_leaves_everything_as_it_was(both, monkeypatch, staged, dies):
    repo, wt = both
    _same(repo)
    if staged:
        _git(repo, "add", "doc.md", "rules/new.toml")
    before, index = _state(repo), _git(repo, "ls-files", "--stage")
    asked = []

    def refused_twice(*a, **kw):
        asked.append((repo / "doc.md").read_text())
        if len(asked) == 1:
            return real(*a, **kw)
        if dies:
            raise dies("in the middle")
        return SAME.G.GitResult(1, "", "no")

    from ddflow.infra.worktree import _merge as M

    real = M._merge_at
    monkeypatch.setattr(M, "_merge_at", refused_twice)
    if dies is KeyboardInterrupt:
        with pytest.raises(KeyboardInterrupt):
            _merge(repo, wt)
    else:
        r = _merge(repo, wt)
        assert not r.ok and ("in the middle" if dies else "no") in r.err
    assert asked == [NEW, "one\ntwo\nthree\n"], "it was tried a second time, out of its way"
    assert _state(repo) == before and _git(repo, "ls-files", "--stage") == index
    assert (repo / "doc.md").read_text() == NEW and not _left(repo)


def test_a_file_the_branch_removes_and_that_is_removed_here_too(both):
    repo, wt = both
    _git(wt, "rm", "-q", "gone.md")
    _git(wt, "commit", "-qm", "gone")
    _same(repo)
    _git(repo, "rm", "-q", "gone.md")
    r = _merge(repo, wt)
    assert r.ok, r.err
    assert not (repo / "gone.md").exists()


def test_a_conflict_elsewhere_puts_them_back(both):
    """git itself fails this one, after it was let past the files that are the same."""
    repo, wt = both
    _land(wt, "elsewhere.txt", "the branch says another thing\n")
    _same(repo)
    _git(repo, "add", "rules/new.toml")
    before, index = _state(repo), _git(repo, "ls-files", "--stage")
    r = _merge(repo, wt)
    assert not r.ok and "elsewhere.txt" in r.err + r.out
    assert _state(repo) == before and _git(repo, "ls-files", "--stage") == index
    assert (repo / "doc.md").read_text() == NEW and not _left(repo)


def _second_try(monkeypatch, answer) -> None:
    from ddflow.infra.worktree import _merge as M

    real, asked = M._merge_at, []

    def merge_at(*a, **kw):
        asked.append(1)
        return real(*a, **kw) if len(asked) == 1 else answer(lambda: real(*a, **kw))

    monkeypatch.setattr(M, "_merge_at", merge_at)


def test_a_file_that_was_gone_and_is_written_by_a_failed_merge_is_named(both, monkeypatch):
    repo, wt = both
    _git(wt, "rm", "-q", "gone.md")
    _git(wt, "commit", "-qm", "gone")
    _same(repo)
    (repo / "gone.md").unlink()

    index = _git(repo, "ls-files", "--stage")

    def fails(_real):
        (repo / "gone.md").write_text("half a merge\n")
        _git(repo, "add", "gone.md")
        return SAME.G.GitResult(1, "", "no")

    _second_try(monkeypatch, fails)
    r = _merge(repo, wt)
    assert not r.ok and "gone.md was written anew meanwhile" in r.err
    assert _git(repo, "ls-files", "--stage") == index, "what was staged is as it was"


@pytest.mark.parametrize("what", ["_not_landed", "rmtree"])
def test_trouble_after_the_landing_does_not_call_it_refused(both, monkeypatch, what):
    repo, wt = both
    _same(repo)

    def broken(*_a, **_kw):
        raise PermissionError("cannot look")

    monkeypatch.setattr(SAME, what, broken)
    r = _merge(repo, wt)
    assert r.ok and "cannot look" in r.note and SAME.FOLDER in r.note
    assert _git(repo, "show", "HEAD:doc.md") == NEW.strip()


def test_a_copy_left_behind_by_an_interrupt_is_named_with_it(both, monkeypatch):
    repo, wt = both
    _same(repo)

    def interrupted(_real):
        (repo / "doc.md").write_text("typed just now\n")
        raise KeyboardInterrupt

    _second_try(monkeypatch, interrupted)
    with pytest.raises(KeyboardInterrupt) as stopped:
        _merge(repo, wt)
    (kept,) = _left(repo)
    assert kept in "".join(getattr(stopped.value, "__notes__", []))


def test_folders_of_killed_landings_do_not_stop_the_next_one(both):
    repo, wt = both
    _same(repo)
    old = repo / ".git" / SAME.FOLDER / "0" / "doc.md"
    old.parent.mkdir(parents=True)
    old.write_text("of a killed landing\n")
    assert _merge(repo, wt).ok
    assert _left(repo) == [str(old)], "and its copies stay where they are"


def test_what_somebody_writes_in_the_middle_is_not_overwritten(both, monkeypatch):
    repo, wt = both
    _same(repo)
    _git(repo, "add", "doc.md")
    index = _git(repo, "ls-files", "--stage")
    from ddflow.infra.worktree import _merge as M

    real, asked = M._merge_at, []

    def meanwhile(*a, **kw):
        asked.append(1)
        if len(asked) == 1:
            return real(*a, **kw)
        (repo / "doc.md").write_text("typed just now\n")
        return SAME.G.GitResult(1, "", "no")

    monkeypatch.setattr(M, "_merge_at", meanwhile)
    r = _merge(repo, wt)
    assert (repo / "doc.md").read_text() == "typed just now\n"
    assert _git(repo, "ls-files", "--stage") == index, "what was staged is as it was"
    (kept,) = _left(repo)
    assert kept in r.err and Path(kept).read_text() == NEW


def test_the_answer_of_the_merge_command_names_them(both):
    from conftest import run_cli

    repo, _wt = both
    _same(repo)
    run_cli(repo, "workflow", "pipeline", "task", "merge")
    _git(repo, "add", ".ddflow")
    _git(repo, "commit", "-qm", "pipeline")
    code, out, err = run_cli(repo, "merge", "T1")
    assert code == 0, out + err
    assert "just as the merge writes it" in out + err
