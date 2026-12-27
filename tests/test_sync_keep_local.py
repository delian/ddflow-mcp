"""`ddflow sync --keep-local`: the base is merged into a DIRTY worktree and the uncommitted work
comes back as it was (B-stale-rules-escape-needs-file-copy), without `git stash`, whose stack every
worktree shares and which the project forbids agents (B-sync-keep-local-uses-git-stash)."""

from __future__ import annotations

import errno
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from test_sync_command import ME, _claimed, _git, _land

from ddflow.api.lifecycle.sync import sync
from ddflow.config import Config
from ddflow.services import setaside as SA
from ddflow.services.cleanup import salvage as SV


@pytest.fixture(autouse=True)
def git_calls(monkeypatch) -> list[tuple]:
    """Every git call ddflow makes; no test here may see a stash among them."""
    from ddflow.adapters import git as G

    seen: list[tuple] = []
    real = G.P.run

    def run(argv, *a, **kw):
        if argv and argv[0] == "git":
            seen.append(tuple(argv[3:]))
        return real(argv, *a, **kw)

    monkeypatch.setattr(G.P, "run", run)
    yield seen
    assert [c for c in seen if "stash" in c] == []


def _keep(repo):
    return sync(repo, item="T1", keep_local=True, agent=ME)


def _folders(repo) -> list[Path]:
    home = SV.home(repo, Config().worktree.salvage_dir)
    return sorted(p for p in home.iterdir() if p.is_dir()) if home.is_dir() else []


def _status(wt) -> list[str]:
    out = _git(wt, "status", "--porcelain", "-uall").splitlines()
    return sorted(x.strip() for x in out)


def _committed(wt, name: str, text: str) -> Path:
    (wt / name).parent.mkdir(parents=True, exist_ok=True)
    (wt / name).write_text(text)
    _git(wt, "add", name)
    _git(wt, "commit", "-qm", name)
    return wt / name


def test_every_kind_of_uncommitted_work_is_as_it_was(repo, git_calls):
    wt = _claimed(repo)
    for name in ("edited", "gone", "gone-staged", "mode", "partly", "untracked-now", "link"):
        _committed(wt, f"src/{name}.txt", f"{name}\n")
    _land(repo, "src/a.py")
    src = wt / "src"
    (src / "edited.txt").write_text("edited here\n")
    (src / "gone.txt").unlink()
    _git(wt, "rm", "-q", "src/gone-staged.txt")
    (src / "mode.txt").chmod(0o755)
    (src / "partly.txt").write_text("staged\n")
    _git(wt, "add", "src/partly.txt")
    (src / "partly.txt").write_text("staged\nand more\n")
    _git(wt, "rm", "-q", "--cached", "src/untracked-now.txt")
    (src / "link.txt").unlink()
    (src / "link.txt").symlink_to("nowhere")
    (src / "added é.bin").write_bytes(b"\x00\xff\r\n")
    _git(wt, "add", "src/added é.bin")
    (src / "new.txt").write_text("untracked\n")
    before, index = _status(wt), _git(wt, "diff", "--cached", "--raw", "HEAD")
    out = _keep(repo)
    assert out.ok, out.reason
    assert out.data["status"] == "merged" and (src / "a.py").exists()
    assert _status(wt) == before and _git(wt, "diff", "--cached", "--raw", "HEAD") == index
    assert (src / "partly.txt").read_text() == "staged\nand more\n"
    assert (src / "added é.bin").read_bytes() == b"\x00\xff\r\n"
    assert os.readlink(src / "link.txt") == "nowhere" and os.access(src / "mode.txt", os.X_OK)
    assert _folders(repo) == [] and _git(repo, "for-each-ref", SV.REF_PREFIX) == ""


def test_without_keep_local_a_dirty_tree_is_still_refused(repo):
    wt = _claimed(repo)
    _land(repo, "src/a.py")
    (wt / "README.md").write_text("dirty\n")
    out = sync(repo, item="T1", agent=ME)
    assert out.data["status"] == "refused"
    assert "--keep-local" in out.reason  # the refusal names the supported way out


def test_a_merge_that_conflicts_leaves_branch_and_work_as_they_were(repo):
    wt = _claimed(repo)
    _land(repo, "src/c.py", "main\n")
    _committed(wt, "src/c.py", "branch\n")
    (wt / "README.md").write_text("dirty\n")
    _git(wt, "add", "README.md")
    head = _git(wt, "rev-parse", "HEAD")
    out = _keep(repo)
    assert out.data["status"] == "conflict" and _git(wt, "rev-parse", "HEAD") == head
    assert (wt / "README.md").read_text() == "dirty\n" and _status(wt) == ["M  README.md"]
    assert _folders(repo) == []


LINES = [f"line {n}\n" for n in range(9)]


def test_an_edit_in_another_place_of_a_file_main_changed_is_merged_in(repo):
    wt = _claimed(repo)
    _land(repo, "src/long.txt", "".join(LINES))
    assert sync(repo, item="T1", agent=ME).ok
    _land(repo, "src/long.txt", "".join(["main's\n", *LINES[1:]]))
    (wt / "src/long.txt").write_text("".join([*LINES[:-1], "mine\n"]))
    _git(wt, "add", "src/long.txt")
    out = _keep(repo)
    assert out.ok and out.data["kept_files"] == [], out.reason
    assert (wt / "src/long.txt").read_text() == "".join(["main's\n", *LINES[1:-1], "mine\n"])
    assert _status(wt) == ["M  src/long.txt"]  # staged work stays staged
    # a merge without a conflict can still be wrong: what was here before is kept, and named
    (folder,) = _folders(repo)
    assert out.data["merged_files"] == ["src/long.txt"]
    assert out.data["kept_copy"] == str(folder) and str(folder) in out.data["text"]
    assert "NOT PUT BACK" not in out.data["text"]
    kept = folder / "files/src/long.txt"
    assert kept.read_text() == "".join([*LINES[:-1], "mine\n"])


@pytest.mark.parametrize("mine", ["edited", "deleted", "staged"])
def test_work_that_conflicts_with_main_never_overwrites_it_and_is_kept(repo, mine):
    wt = _claimed(repo)
    _land(repo, "README.md", "base\n")
    (wt / "other.txt").write_text("fine\n")
    _git(wt, "add", "other.txt")
    if mine == "deleted":
        (wt / "README.md").unlink()
    else:
        (wt / "README.md").write_text("local\n")
    if mine == "staged":
        _git(wt, "add", "README.md")
    out = _keep(repo)
    assert out.data["status"] == "merged" and out.data["kept_files"] == ["README.md"]
    assert (wt / "README.md").read_text() == "base\n" and _status(wt) == ["A  other.txt"]
    (folder,) = _folders(repo)
    text = out.data["text"]
    assert out.data["kept_copy"] == str(folder) and str(folder) in text and "README.md" in text
    if mine == "deleted":
        assert "deleted" in text
    else:
        assert (folder / "files" / "README.md").read_text() == "local\n"
    (entry,) = SV.entries(folder.parent, 30)
    assert entry.item == wt.name  # `ddflow cleanup` lists it, with its age


def test_an_untracked_file_main_adds_too_is_not_overwritten_and_the_others_never_move(repo):
    wt = _claimed(repo)
    _land(repo, "src/same.txt", "main's\n")
    _land(repo, "src/equal.txt", "equal\n")
    (wt / "src").mkdir(exist_ok=True)
    (wt / "src/same.txt").write_text("mine\n")
    (wt / "src/equal.txt").write_text("equal\n")
    (wt / "far.txt").write_text("untracked\n")
    inode = (wt / "far.txt").stat().st_ino
    out = _keep(repo)
    assert out.data["status"] == "merged" and out.data["kept_files"] == ["src/same.txt"]
    assert (wt / "src/same.txt").read_text() == "main's\n"
    (folder,) = _folders(repo)
    assert (folder / "files/src/same.txt").read_text() == "mine\n"
    assert (wt / "far.txt").stat().st_ino == inode and _status(wt) == ["?? far.txt"]


def test_a_folder_in_the_place_of_a_file_comes_back(repo):
    wt = _claimed(repo)
    _committed(wt, "thing", "a file\n")
    _land(repo, "src/a.py")
    (wt / "thing").unlink()
    (wt / "thing").mkdir()
    (wt / "thing/inside.txt").write_text("now a folder\n")
    before = _status(wt)
    out = _keep(repo)
    assert out.ok and not out.data["kept_copy"], out.reason
    assert _status(wt) == before and (wt / "thing/inside.txt").read_text() == "now a folder\n"


def test_files_behind_a_link_out_of_the_tree_are_never_touched(repo, tmp_path):
    """A tracked folder replaced by a link: what is found through it belongs to somebody else."""
    wt, outside = _claimed(repo), tmp_path / "outside"
    _committed(wt, "lib/x.txt", "tracked\n")
    _land(repo, "src/a.py")
    (outside / "empty").mkdir(parents=True)
    (outside / "x.txt").write_text("not ours\n")
    (wt / "lib/x.txt").unlink()
    (wt / "lib").rmdir()
    (wt / "lib").symlink_to(outside)
    before = _status(wt)
    out = _keep(repo)
    assert out.ok and not out.data["kept_copy"], out.reason
    assert _status(wt) == before and (wt / "lib").readlink() == outside
    assert (outside / "x.txt").read_text() == "not ours\n" and (outside / "empty").is_dir()


def test_an_ignored_link_in_a_tracked_folders_place_is_moved_away_and_back(repo, tmp_path):
    """Git does not list it, and all below it is outside."""
    wt, outside = _claimed(repo), tmp_path / "outside"
    _committed(wt, "lib/x.txt", "tracked\n")
    _committed(wt, ".gitignore", "/lib\n")
    _land(repo, "src/a.py")
    (outside / "x.txt").mkdir(parents=True)  # an empty folder in the place of the tracked file
    (wt / "lib/x.txt").unlink()
    (wt / "lib").rmdir()
    (wt / "lib").symlink_to(outside)
    (wt / "README.md").write_text("mine\n")
    before = _status(wt)
    out = _keep(repo)
    assert out.ok and not out.data["kept_copy"] and _status(wt) == before, out.reason
    assert (outside / "x.txt").is_dir() and (wt / "lib").readlink() == outside


@pytest.mark.parametrize("name", ["secret.env", "secret.env/inner"], ids=["at it", "below it"])
def test_an_ignored_file_in_the_place_of_one_main_adds_is_not_overwritten(repo, name):
    """Git merges over ignored files without a word."""
    wt = _claimed(repo)
    _committed(wt, ".gitignore", "secret.env\n")
    (wt / "secret.env").write_text("the only copy\n")
    (repo / name).parent.mkdir(exist_ok=True)
    (repo / name).write_text("main's\n")
    _git(repo, "add", "-f", name)
    _git(repo, "commit", "-qm", "main adds it")
    out = _keep(repo)
    assert out.data["kept_files"] == ["secret.env"], out.reason
    assert (wt / name).read_text() == "main's\n"
    assert (_folders(repo)[0] / "files/secret.env").read_text() == "the only copy\n"


def test_ignored_files_in_a_folder_main_puts_a_file_in_the_place_of_are_kept(repo):
    """Git removes the folder and them, without a word."""
    wt = _claimed(repo)
    _committed(wt, ".gitignore", "*.log\n")
    _land(repo, "build", "a file\n")
    (wt / "build/deep").mkdir(parents=True)
    (wt / "build/deep/x.log").write_text("the only copy\n")
    out = _keep(repo)
    assert out.data["kept_files"] == ["build/deep/x.log"], out.reason
    assert (wt / "build").read_text() == "a file\n"
    assert (_folders(repo)[0] / "files/build/deep/x.log").read_text() == "the only copy\n"


def test_a_repository_of_its_own_in_the_way_refuses(repo):
    wt = _claimed(repo)
    _land(repo, "vendor", "a file\n")
    (wt / "vendor/lib").mkdir(parents=True)
    _git(wt / "vendor/lib", "init", "-q")
    out = _keep(repo)
    assert out.data["status"] == "refused" and "vendor/lib" in out.reason
    assert (wt / "vendor/lib/.git").is_dir() and _folders(repo) == []


@pytest.mark.parametrize("flag", ["--assume-unchanged", "--skip-worktree"])
def test_an_edit_git_was_told_not_to_see_is_never_overwritten(repo, flag):
    wt = _claimed(repo)
    _land(repo, "README.md", "main's\n")
    _git(wt, "update-index", flag, "README.md")
    (wt / "README.md").write_text("mine, unseen\n")
    out = _keep(repo)
    assert out.data["status"] == "refused" and "README.md" in out.reason
    assert "is marked" in out.reason  # not git's own words, which do not say why
    assert (wt / "README.md").read_text() == "mine, unseen\n"


def test_a_marked_file_without_an_edit_is_no_obstacle(repo):
    """As every file outside a sparse checkout is marked."""
    wt = _claimed(repo)
    _land(repo, "README.md", "main's\n")
    _git(wt, "update-index", "--skip-worktree", "README.md")
    (wt / "other.txt").write_text("mine\n")
    assert _keep(repo).ok


def test_work_is_not_put_behind_a_link_main_made(repo, tmp_path):
    wt, outside = _claimed(repo), tmp_path / "outside"
    outside.mkdir()
    (repo / "lib").symlink_to(outside)
    _git(repo, "add", "lib")
    _git(repo, "commit", "-qm", "lib is a link")
    (wt / "lib").mkdir()
    (wt / "lib/x.txt").write_text("mine\n")
    out = _keep(repo)
    assert out.data["kept_files"] == ["lib/x.txt"] and list(outside.iterdir()) == []
    assert (_folders(repo)[0] / "files/lib/x.txt").read_text() == "mine\n"


def test_an_ignored_file_announced_to_git_is_so_afterwards(repo):
    wt = _claimed(repo)
    _committed(wt, ".gitignore", "*.log\n")
    _land(repo, "src/a.py")
    (wt / "x.log").write_text("mine\n")
    _git(wt, "add", "-fN", "x.log")
    before = _status(wt)
    out = _keep(repo)
    assert out.ok and not out.data["kept_copy"] and _status(wt) == before, out.reason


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


def test_an_empty_folder_in_the_place_of_a_file_is_no_obstacle(repo):
    wt = _claimed(repo)
    _committed(wt, "thing", "a file\n")
    _land(repo, "src/a.py")
    (wt / "thing").unlink()
    (wt / "thing/deep").mkdir(parents=True)
    out = _keep(repo)
    assert out.ok and not out.data["kept_copy"], out.reason
    assert _status(wt) == ["D thing"]


def test_a_file_written_while_the_merge_ran_is_not_overwritten(repo, monkeypatch):
    from ddflow.services import branchsync as BS

    wt = _claimed(repo)
    _land(repo, "src/a.py")
    (wt / "README.md").write_text("mine\n")
    real = BS._bring_base

    def bring(*a):
        out = real(*a)
        (wt / "README.md").write_text("written meanwhile\n")
        return out

    monkeypatch.setattr(BS, "_bring_base", bring)
    out = _keep(repo)
    assert out.data["kept_files"] == ["README.md"]
    assert (wt / "README.md").read_text() == "written meanwhile\n"
    assert (_folders(repo)[0] / "files/README.md").read_text() == "mine\n"


def test_a_file_written_right_before_ours_goes_back_is_not_overwritten(repo, monkeypatch):
    """After every check that is made once: at the moment our file is about to take its place."""
    wt = _claimed(repo)
    _land(repo, "src/a.py")
    (wt / "README.md").write_text("mine\n")
    real, armed = SA._place, [1]

    def place(src, dst):
        if armed and dst == wt / "README.md" and "files" in src.parts:
            armed.clear()
            dst.write_text("written meanwhile\n")
        return real(src, dst)

    monkeypatch.setattr(SA, "_place", place)
    out = _keep(repo)
    assert out.data["kept_files"] == ["README.md"]
    assert (wt / "README.md").read_text() == "written meanwhile\n"
    assert (_folders(repo)[0] / "files/README.md").read_text() == "mine\n"


def test_an_edit_made_while_the_file_was_being_set_aside_is_merged_not_lost(repo, monkeypatch):
    wt = _claimed(repo)
    _land(repo, "src/long.txt", "".join(LINES))
    assert sync(repo, item="T1", agent=ME).ok
    _land(repo, "src/long.txt", "".join(["main's\n", *LINES[1:]]))
    (wt / "src/long.txt").write_text("".join([*LINES[:-1], "mine\n"]))
    real = SA._describe

    def describe(aside, tree):  # the files are listed and hashed, not yet moved
        real(aside, tree)
        (wt / "src/long.txt").write_text("".join([*LINES[:-1], "mine, later\n"]))

    monkeypatch.setattr(SA, "_describe", describe)
    out = _keep(repo)
    assert out.ok and out.data["kept_files"] == [], out.reason
    assert (wt / "src/long.txt").read_text() == "".join(["main's\n", *LINES[1:-1], "mine, later\n"])


def test_a_file_only_announced_to_git_is_so_afterwards(repo):
    wt = _claimed(repo)
    _land(repo, "src/a.py")
    (wt / "new.txt").write_text("not staged yet\n")
    _git(wt, "add", "-N", "new.txt")
    before = _status(wt)
    out = _keep(repo)
    assert out.ok and not out.data["kept_copy"], out.reason
    assert _status(wt) == before and _git(wt, "diff", "--cached", "--name-only") == ""
    assert (wt / "new.txt").read_text() == "not staged yet\n"


def _conflicted_index(wt) -> str:  # as a failed `git apply --3way` leaves it: no merge runs
    lines = []
    for stage, text in enumerate(("old", "ours", "theirs"), start=1):
        (wt / "x").write_text(text)
        lines.append(f"100644 {_git(wt, 'hash-object', '-w', 'x')} {stage}\tREADME.md")
    (wt / "x").unlink()
    subprocess.run(
        ["git", "-C", str(wt), "update-index", "--index-info"],
        input="0 " + "0" * 40 + "\tREADME.md\n" + "\n".join(lines) + "\n",
        text=True,
        check=True,
    )
    return "a merge is already in progress"


def _flagged(wt) -> str:
    (wt / "README.md").write_text("staged\n")
    _git(wt, "add", "README.md")
    _git(wt, "update-index", "--assume-unchanged", "README.md")
    return "README.md"


@pytest.mark.parametrize("state", [_conflicted_index, _flagged])
def test_an_index_that_could_not_be_put_back_as_it_is_refuses(repo, state):
    wt = _claimed(repo)
    _land(repo, "src/a.py")
    says = state(wt)
    before = _git(wt, "ls-files", "--stage", "-v", "README.md")
    out = _keep(repo)
    assert out.data["status"] == "refused" and says in out.reason
    assert _git(wt, "ls-files", "--stage", "-v", "README.md") == before and _folders(repo) == []


def test_an_event_log_both_sides_appended_to_keeps_every_line(repo):
    wt = _claimed(repo)
    (repo / ".gitattributes").write_text("*.jsonl merge=union\n")
    _git(repo, "add", ".gitattributes")
    _land(repo, "log.jsonl", "1\n")
    assert sync(repo, item="T1", agent=ME).ok
    _land(repo, "log.jsonl", "1\n2 main\n")
    (wt / "log.jsonl").write_text("1\n2 mine\n")
    out = _keep(repo)
    assert out.ok and out.data["kept_files"] == [], out.reason
    assert sorted((wt / "log.jsonl").read_text().splitlines()) == ["1", "2 main", "2 mine"]


# -- when something fails midway: the work is in the tree or in the folder, and the reader is told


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

    def replace(src, dst):
        raise OSError(errno.EXDEV, "another filesystem")

    monkeypatch.setattr(SA.fsio, "replace_path", replace)
    out = _keep(repo)
    assert out.data["kept_files"] == (["README.md"] if full else [])
    assert target.read_text() == (was if full else "mine\n")
    assert os.access(target, os.X_OK) is not full
    if full:
        assert (_folders(repo)[0] / "files/README.md").read_text() == "mine\n"


@pytest.mark.parametrize("staged_only", [False, True], ids=["edited", "staged only"])
def test_a_move_to_another_filesystem_that_breaks_off_leaves_the_file_whole(
    repo, monkeypatch, staged_only
):
    wt = _claimed(repo)
    _land(repo, "src/a.py")
    was = (wt / "README.md").read_text()
    (wt / "README.md").write_text("mine, and long\n")
    if staged_only:
        _git(wt, "add", "README.md")
        (wt / "README.md").write_text(was)
    here, real = (wt / "README.md").read_text(), Path.open

    def replace(src, dst):
        raise OSError(errno.EXDEV, "another filesystem")

    class Full:
        def __init__(self, fh):
            self.fh = fh

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self.fh.close()

        def write(self, data):
            self.fh.write(data[:2])
            self.fh.flush()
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
    _git(wt, "add", "-N", "new.txt")
    real = SA.G.run

    def run(tree, *a, **kw):
        if "checkout-index" in a or "--intent-to-add" in a:
            raise SA.G.GitError("index.lock exists")
        return real(tree, *a, **kw)

    monkeypatch.setattr(SA.G, "run", run)
    out = _keep(repo)
    assert out.data["status"] == "refused" and "new.txt" in out.reason
    assert "README.md" not in out.reason and _folders(repo)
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
    assert left in out.data["text"] and left in out.data["detail"]


def test_staged_work_that_was_merged_is_named_and_kept_too(repo):
    """The file itself is as the commit had it: only what was staged differs, and is merged."""
    wt = _claimed(repo)
    _land(repo, "src/long.txt", "".join(LINES))
    assert sync(repo, item="T1", agent=ME).ok
    _land(repo, "src/long.txt", "".join(["main's\n", *LINES[1:]]))
    mine = "".join([*LINES[:-1], "mine\n"])
    (wt / "src/long.txt").write_text(mine)
    _git(wt, "add", "src/long.txt")
    (wt / "src/long.txt").write_text("".join(LINES))
    out = _keep(repo)
    assert out.data["merged_files"] == ["src/long.txt"] and "staged/" in out.data["text"]
    assert (_folders(repo)[0] / "staged/src/long.txt").read_text() == mine
    assert _git(wt, "show", ":src/long.txt").splitlines()[::8] == ["main's", "mine"]


@pytest.mark.parametrize("attribute", ["-merge", "binary", "merge=their-own-driver"])
def test_a_file_git_may_not_merge_as_text_is_not(repo, attribute):
    wt = _claimed(repo)
    (repo / ".gitattributes").write_text(f"*.lock {attribute}\n")
    _git(repo, "add", ".gitattributes")
    _land(repo, "x.lock", "".join(LINES))
    assert sync(repo, item="T1", agent=ME).ok
    theirs = "".join(["main's\n", *LINES[1:]])
    _land(repo, "x.lock", theirs)
    (wt / "x.lock").write_text("".join([*LINES[:-1], "mine\n"]))
    out = _keep(repo)
    assert out.data["kept_files"] == ["x.lock"] and (wt / "x.lock").read_text() == theirs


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


def test_a_clean_tree_makes_no_folder(repo):
    _claimed(repo)
    _land(repo, "src/a.py")
    out = _keep(repo)
    assert out.ok and not out.data["kept_copy"] and _folders(repo) == []
