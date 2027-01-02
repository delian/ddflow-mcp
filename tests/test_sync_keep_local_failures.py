"""`ddflow sync --keep-local` when something fails midway: the work is in the tree or in the folder,
whole, and the reader is told which (B-sync-keep-local-uses-git-stash)."""

from __future__ import annotations

import errno
import json
from pathlib import Path

import pytest
from test_sync_command import ME, _claimed, _git, _land
from test_sync_keep_local import (  # noqa: F401 -- git_calls is a fixture every test here has too
    _committed,
    _folders,
    _keep,
    _status,
    git_calls,
)

from ddflow.config import Config
from ddflow.infra.log import EventLog
from ddflow.services import setaside as SA
from ddflow.services.cleanup import salvage as SV


def test_an_undo_with_a_folder_still_in_a_files_place_puts_everything_back(repo, monkeypatch):
    wt = _claimed(repo)
    _committed(wt, "thing", "a file\n")
    _land(repo, "src/a.py")
    (wt / "thing").unlink()
    (wt / "thing").mkdir()
    (wt / "thing/inside.txt").write_text("mine\n")
    before, real = _status(wt), SA._move

    def move(src, dst):
        if Path(src).name == "inside.txt":
            raise OSError("disk full")
        return real(src, dst)

    monkeypatch.setattr(SA, "_move", move)
    out = _keep(repo)
    assert out.data["status"] == "refused" and "could not be put back" not in out.reason
    assert _status(wt) == before and _folders(repo) == []


def test_a_file_that_cannot_be_moved_refuses_and_puts_the_others_back(repo, monkeypatch):
    wt = _claimed(repo)
    _land(repo, "src/a.py")
    _committed(wt, "z.txt", "z\n")
    (wt / "README.md").write_text("mine\n")
    (wt / "z.txt").write_text("mine too\n")
    head, real = _git(wt, "rev-parse", "HEAD"), SA._move

    def move(src, dst):
        if Path(src) == wt / "z.txt":
            raise OSError("disk full")
        return real(src, dst)

    monkeypatch.setattr(SA, "_move", move)
    out = _keep(repo)
    assert out.data["status"] == "refused" and "disk full" in out.reason
    assert _git(wt, "rev-parse", "HEAD") == head
    assert (wt / "README.md").read_text() == "mine\n" and (wt / "z.txt").read_text() == "mine too\n"
    assert _folders(repo) == []


def test_a_file_that_cannot_be_put_back_leaves_mains_version_in_the_tree(repo, monkeypatch):
    wt = _claimed(repo)
    _land(repo, "src/a.py")
    was = (wt / "README.md").read_text()
    (wt / "README.md").write_text("mine\n")
    real = SA._place

    def place(src, dst):
        if "files" in src.parts:
            raise OSError("disk full")
        return real(src, dst)

    monkeypatch.setattr(SA, "_place", place)
    out = _keep(repo)
    assert out.data["kept_files"] == ["README.md"]
    assert (wt / "README.md").read_text() == was and _status(wt) == []
    assert (_folders(repo)[0] / "files/README.md").read_text() == "mine\n"


def _elsewhere(real):
    """A rename as it is when the salvage folder is on another filesystem than the tree."""

    def replace(src, dst):
        if Path(src).parent != Path(dst).parent:
            raise OSError(errno.EXDEV, "another filesystem")
        return real(src, dst)

    return replace


@pytest.mark.parametrize("how", ["a new file", "an open handle", "both"])
def test_what_an_editor_writes_during_a_move_to_another_filesystem_is_not_lost(
    repo, monkeypatch, how
):
    wt = _claimed(repo)
    _land(repo, "src/a.py")
    target, real = wt / "README.md", SA._copy
    target.write_text("mine\n")
    with target.open("a") as handle:

        def copy(source, at):
            real(source, at)
            if "files" in at.parts and how != "an open handle":
                target.write_text("newer\n")
            if "files" in at.parts and how != "a new file":
                handle.write("more\n")
                handle.flush()

        monkeypatch.setattr(SA, "_copy", copy)
        monkeypatch.setattr(SA.fsio, "replace_path", _elsewhere(SA.fsio.replace_path))
        out = _keep(repo)
    assert out.data["status"] == "refused"
    if how == "a new file":  # both versions are there, and the answer says where the first is
        assert target.read_text() == "newer\n" and str(_folders(repo)[0]) in out.reason
        assert (_folders(repo)[0] / "files/README.md").read_text() == "mine\n"
    elif how == "an open handle":
        assert target.read_text() == "mine\nmore\n" and _folders(repo) == []
    held = wt / ".ddflow-moving-0"
    assert held.exists() is (how == "both") and (str(held) in out.reason) is held.exists()
    if how == "both":  # the path is taken, so the first version stays beside it and is named
        assert target.read_text() == "newer\n" and held.read_text() == "mine\nmore\n"


@pytest.mark.parametrize("full", [False, True], ids=["enough room", "disk full"])
def test_a_folder_on_another_filesystem_works_and_never_leaves_half_a_file(repo, monkeypatch, full):
    wt = _claimed(repo)
    _land(repo, "src/a.py")
    was, target = (wt / "README.md").read_text(), wt / "README.md"
    target.write_text("mine\n")
    target.chmod(0o755)
    real = Path.chmod

    def no_link(self, other):
        if self.exists():
            raise FileExistsError(self)
        raise OSError("another filesystem")

    def chmod(self, *a, **kw):
        if full and self == target and self.read_text() == "mine\n":
            raise OSError("disk full")
        return real(self, *a, **kw)

    monkeypatch.setattr(Path, "hardlink_to", no_link)
    monkeypatch.setattr(Path, "chmod", chmod)

    replace = _elsewhere(SA.fsio.replace_path)

    monkeypatch.setattr(SA.fsio, "replace_path", replace)
    out = _keep(repo)
    assert out.data["kept_files"] == (["README.md"] if full else [])
    assert target.read_text() == (was if full else "mine\n")
    assert bool(target.stat().st_mode & 0o100) is not full
    if full:
        assert (_folders(repo)[0] / "files/README.md").read_text() == "mine\n"


@pytest.mark.parametrize("late", [False, True], ids=["at the write", "at the close"])
@pytest.mark.parametrize("staged_only", [False, True], ids=["edited", "staged only"])
def test_a_move_to_another_filesystem_that_breaks_off_leaves_the_file_whole(
    repo, monkeypatch, staged_only, late
):
    wt = _claimed(repo)
    _land(repo, "src/a.py")
    was = (wt / "README.md").read_text()
    (wt / "README.md").write_text("mine, and long\n")
    if staged_only:
        _git(wt, "add", "README.md")
        (wt / "README.md").write_text(was)
    here, real = (wt / "README.md").read_text(), Path.open

    replace = _elsewhere(SA.fsio.replace_path)

    class Full:
        def __init__(self, fh):
            self.fh = fh

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self.fh.close()
            if late:  # as a network filesystem tells of it
                raise OSError(errno.ENOSPC, "disk full")

        def flush(self):
            self.fh.flush()

        def write(self, data):
            self.fh.write(data[:2])
            self.fh.flush()
            if not late:
                raise OSError(errno.ENOSPC, "disk full")

    def half(self, mode="r", *a, **kw):
        fh = real(self, mode, *a, **kw)
        return Full(fh) if mode == "xb" and "files" in self.parts else fh

    monkeypatch.setattr(SA.fsio, "replace_path", replace)
    monkeypatch.setattr(Path, "open", half)
    before = _status(wt)
    out = _keep(repo)
    assert out.data["status"] == "refused" and _status(wt) == before
    assert (wt / "README.md").read_text() == here and _folders(repo) == []


def test_a_file_that_cannot_leave_the_tree_for_another_filesystem_leaves_no_copy(repo, monkeypatch):
    wt = _claimed(repo)
    _land(repo, "src/a.py")
    (wt / "README.md").write_text("mine\n")
    real, copies, elsewhere = SA.fsio.unlink, [], _elsewhere(SA.fsio.replace_path)

    def replace(src, dst):
        copies.append(Path(dst))
        return elsewhere(src, dst)

    def unlink(path, **kw):
        if Path(path).parent == wt:
            raise OSError("read-only")
        return real(path, **kw)

    monkeypatch.setattr(SA.fsio, "replace_path", replace)
    monkeypatch.setattr(SA.fsio, "unlink", unlink)
    monkeypatch.setattr(SA, "_undo", lambda *a: None)  # what the move itself leaves behind
    out = _keep(repo)
    assert out.data["status"] == "refused" and "read-only" in out.reason
    assert (wt / "README.md").read_text() == "mine\n" and copies and not copies[0].exists()


def test_a_name_for_the_folder_is_not_looked_for_without_end(repo, monkeypatch):
    wt = _claimed(repo)
    _land(repo, "src/a.py")
    (wt / "README.md").write_text("mine\n")
    real, tries = Path.mkdir, []

    def mkdir(self, *a, **kw):
        if self.name.startswith("sync-"):
            tries.append(self)
            if len(tries) > 1000:
                raise AssertionError("no end")
            raise FileExistsError(self)
        return real(self, *a, **kw)

    monkeypatch.setattr(Path, "mkdir", mkdir)
    out = _keep(repo)
    assert out.data["status"] == "refused" and str(tries[0].parent) in out.reason
    assert (wt / "README.md").read_text() == "mine\n"


@pytest.mark.parametrize("how", ["update-index", "add"], ids=["staged", "announced"])
def test_a_staging_that_fails_is_told_and_its_copy_stays(repo, monkeypatch, how):
    wt = _claimed(repo)
    _land(repo, "src/a.py")
    (wt / "new.txt").write_text("mine\n")
    _git(wt, "add", *(["-N"] if how == "add" else []), "new.txt")
    real, back, armed = SA.G.run, SA.back, []

    def run(tree, *a, **kw):
        if armed and how in a:
            raise SA.G.GitError("index.lock exists")
        return real(tree, *a, **kw)

    monkeypatch.setattr(SA.G, "run", run)
    monkeypatch.setattr(SA, "back", lambda *a: armed.append(1) or back(*a))
    out = _keep(repo)
    assert out.data["kept_files"] == ["new.txt"] and "staged" in out.data["text"]
    assert (wt / "new.txt").read_text() == "mine\n"
    if how != "add":
        assert (_folders(repo)[0] / "staged/new.txt").read_text() == "mine\n"


def test_an_undo_that_cannot_announce_a_file_again_says_so(repo, monkeypatch):
    wt = _claimed(repo)
    _land(repo, "src/a.py")
    (wt / "README.md").write_text("mine\n")
    (wt / "new.txt").write_text("mine\n")
    (wt / "staged.txt").write_text("mine\n")
    _git(wt, "add", "staged.txt")
    _git(wt, "add", "-N", "new.txt")
    real = SA.G.run

    def run(tree, *a, **kw):
        if "checkout-index" in a or "-N" in a:
            raise SA.G.GitError("index.lock exists")
        return real(tree, *a, **kw)

    monkeypatch.setattr(SA.G, "run", run)
    out = _keep(repo)
    assert out.data["status"] == "refused" and "new.txt" in out.reason
    # only what did not come back is named, and as what it is: its content is in the tree
    assert "README.md" not in out.reason and "staged.txt" not in out.reason
    assert "could not be put back" not in out.reason and "git add -N" in out.reason
    assert _git(wt, "diff", "--cached", "--name-only") == "staged.txt"
    assert (wt / "README.md").read_text() == (wt / "new.txt").read_text() == "mine\n"


@pytest.mark.parametrize("what", ["folder", "ref"])
def test_a_folder_or_ref_that_cannot_be_removed_is_told_and_the_work_is_back(
    repo, monkeypatch, what
):
    wt = _claimed(repo)
    _land(repo, "src/a.py")
    (wt / "README.md").write_text("mine\n")
    if what == "ref":
        monkeypatch.setattr(SA.G, "delete_ref", lambda *a, **kw: False)
    else:

        def rmtree(path, *, ignore_errors=True):
            if not ignore_errors:
                raise OSError("busy")

        monkeypatch.setattr(SA.fsio, "rmtree", rmtree)
    out = _keep(repo)
    assert out.ok and out.data["kept_files"] == [] and "NOT PUT BACK" not in out.data["text"]
    assert (wt / "README.md").read_text() == "mine\n"
    left = SV.REF_PREFIX if what == "ref" else str(_folders(repo)[0])
    assert left in out.data["text"] and left in out.data["left_over"]


@pytest.mark.parametrize("all_but_the_folder", [False, True])
def test_a_folder_removed_in_part_is_still_known_to_cleanup(repo, monkeypatch, all_but_the_folder):
    """It is known by its manifest, whatever of it the removal took before it failed."""
    wt = _claimed(repo)
    _land(repo, "src/a.py")
    (wt / "README.md").write_text("mine\n")
    real = SA.fsio.rmtree

    def rmtree(path, *, ignore_errors=True):
        (Path(path) / SV.MANIFEST).unlink(missing_ok=True)  # the order is the system's
        if all_but_the_folder:
            real(path)
            Path(path).mkdir()
        raise OSError("busy")

    monkeypatch.setattr(SA.fsio, "rmtree", rmtree)
    out = _keep(repo)
    [folder] = _folders(repo)
    home = SV.home(repo, Config().worktree.salvage_dir)
    assert out.ok and str(folder) in out.data["left_over"]
    assert [e.path for e in SV.entries(home, 30)] == [str(folder)]


def test_a_left_over_folder_is_told_after_a_conflict_too(repo, monkeypatch):
    wt = _claimed(repo)
    _land(repo, "src/c.py", "main\n")
    _committed(wt, "src/c.py", "branch\n")
    (wt / "README.md").write_text("mine\n")
    monkeypatch.setattr(SA.G, "delete_ref", lambda *a, **kw: False)
    out = _keep(repo)
    assert out.data["status"] == "conflict" and (wt / "README.md").read_text() == "mine\n"
    assert SV.REF_PREFIX in out.reason and "src/c.py" in out.reason


@pytest.mark.parametrize("staged_only", [False, True], ids=["edited", "staged only"])
def test_copies_that_cannot_be_removed_do_not_undo_a_merge_that_happened(
    repo, monkeypatch, staged_only
):
    wt = _claimed(repo)
    _land(repo, "src/a.py")
    was = (wt / "README.md").read_text()
    (wt / "README.md").write_text("mine\n")
    _git(wt, "add", "README.md")
    if staged_only:
        (wt / "README.md").write_text(was)
    before, real, home = _status(wt), SA.fsio.unlink, SV.home(repo, Config().worktree.salvage_dir)

    def unlink(path, **kw):
        if home in Path(path).parents and SA._is_there(Path(path)) and merged:
            raise OSError("read-only")
        return real(path, **kw)

    def rmtree(path, *, ignore_errors=True):
        raise OSError("read-only")

    merged: list[int] = []
    monkeypatch.setattr(SA.fsio, "unlink", unlink)
    monkeypatch.setattr(SA.fsio, "rmtree", rmtree)
    monkeypatch.setattr(SA, "_restage", _after(SA._restage, lambda: merged.append(1)))
    out = _keep(repo)
    assert out.ok and out.data["status"] == "merged" and out.data["kept_files"] == []
    assert _status(wt) == before and str(_folders(repo)[0]) in out.data["left_over"]
    synced = [e for e in EventLog(repo, ME).read_all() if e.kind == "branch.synced"]
    assert len(synced) == 1


def _after(real, then):
    def run(*a):
        got = real(*a)
        then()
        return got

    return run


def test_a_crash_after_the_work_was_set_aside_leaves_it_whole_and_listed(repo, monkeypatch):
    from ddflow.services import branchsync as BS

    wt = _claimed(repo)
    _land(repo, "src/a.py")
    (wt / "README.md").write_text("staged\n")
    _git(wt, "add", "README.md")
    (wt / "README.md").write_text("mine\n")

    def crash(*a):
        raise KeyboardInterrupt

    monkeypatch.setattr(BS, "_bring_base", crash)
    with pytest.raises(KeyboardInterrupt):
        _keep(repo)
    (folder,) = _folders(repo)
    assert (folder / "files/README.md").read_text() == "mine\n"
    assert (folder / "staged/README.md").read_text() == "staged\n"
    body = json.loads((folder / SV.MANIFEST).read_text())
    assert body["tree"] == str(wt) and [f["path"] for f in body["files"]] == ["README.md"]
    (entry,) = SV.entries(folder.parent, 30)
    assert entry.age_days == 0


def test_an_abort_that_failed_leaves_the_work_in_the_folder(repo, monkeypatch):
    from ddflow.services import branchsync as BS

    wt = _claimed(repo)
    _land(repo, "src/c.py", "main\n")
    _committed(wt, "src/c.py", "branch\n")
    (wt / "README.md").write_text("mine\n")
    real = BS.W.git

    def git(tree, *a, **kw):
        if a[:2] == ("merge", "--abort"):
            return BS.W.GitResult(1, "", "simulated git failure")
        return real(tree, *a, **kw)

    monkeypatch.setattr(BS.W, "git", git)
    out = _keep(repo)
    (folder,) = _folders(repo)
    assert out.data["status"] == "conflict" and str(folder) in out.reason
    assert (folder / "files/README.md").read_text() == "mine\n"


def test_what_an_open_handle_writes_to_the_version_that_makes_room_is_kept(repo, monkeypatch):
    wt = _claimed(repo)
    _land(repo, "src/a.py")
    target, move, place = wt / "README.md", SA._move, SA._place
    was = target.read_text()
    target.write_text("mine\n")
    handles = []

    def moved(src, dst):
        if "met" in dst.parts:
            handles.append(src.open("a"))
        move(src, dst)

    def placed(source, at):
        place(source, at)
        if handles and at == target:
            handles[0].write("newer\n")
            handles[0].close()

    monkeypatch.setattr(SA, "_move", moved)
    monkeypatch.setattr(SA, "_place", placed)
    out = _keep(repo)
    assert out.data["status"] == "merged" and out.data["kept_files"] == ["README.md"]
    assert target.read_text() == "mine\n" and "met/" in out.data["text"]
    assert (_folders(repo)[0] / "met/README.md").read_text() == was + "newer\n"
