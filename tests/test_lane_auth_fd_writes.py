"""AA-lane-auth-fd-writes: a login copy is written, and removed, relative to directory fds opened
with O_NOFOLLOW from the lane's home down, so a process left running in the home cannot swap a
checked directory for a symlink between the check and the write (critic #17 of AA-lane-native-auth).

The race is simulated by swapping a directory for a symlink to the real home right after the
lane's home is opened: a check-then-write by path would write through it; the fd walk refuses."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from ddflow.adapters import fsio_beneath as fsio
from ddflow.services.lanes import auth as AU

REL = Path(".claude/.credentials.json")
LOGIN = "FAKE-LOGIN-0"


@pytest.fixture
def real_home(tmp_path):
    h = tmp_path / "real-home"
    (h / ".claude").mkdir(parents=True)
    (h / REL).write_text(LOGIN)
    return h


def test_write_beneath_makes_the_directories_and_a_0400_file(tmp_path):
    root = tmp_path / "lane"
    root.mkdir()
    fsio.write_beneath(root, REL, b"x", mode=0o400)
    assert (root / REL).read_bytes() == b"x" and ((root / REL).stat().st_mode & 0o777) == 0o400
    assert ((root / ".claude").stat().st_mode & 0o777) == 0o700


def test_a_symlinked_component_is_refused_and_its_target_untouched(tmp_path, real_home):
    root = tmp_path / "lane"
    root.mkdir()
    (root / ".claude").symlink_to(real_home / ".claude")
    with pytest.raises(OSError):
        fsio.write_beneath(root, REL, b"x", mode=0o400)
    assert (real_home / REL).read_text() == LOGIN


def test_a_symlink_or_stale_file_in_the_final_place_is_replaced_not_followed(tmp_path):
    root = tmp_path / "lane"
    (root / ".claude").mkdir(parents=True)
    victim = tmp_path / "victim"
    victim.write_text("keep")
    (root / REL).symlink_to(victim)
    fsio.write_beneath(root, REL, b"new", mode=0o400)
    assert not (root / REL).is_symlink() and (root / REL).read_bytes() == b"new"
    assert victim.read_text() == "keep"
    fsio.write_beneath(root, REL, b"newer", mode=0o400)  # a stale 0400 copy is replaced too
    assert (root / REL).read_bytes() == b"newer"


def test_a_directory_in_the_final_place_is_refused(tmp_path):
    root = tmp_path / "lane"
    (root / REL).mkdir(parents=True)
    with pytest.raises(IsADirectoryError):
        fsio.write_beneath(root, REL, b"x", mode=0o400)


def test_unlink_beneath_removes_a_file_or_a_link_itself_and_never_follows(tmp_path, real_home):
    root = tmp_path / "lane"
    root.mkdir()
    fsio.write_beneath(root, REL, b"x", mode=0o400)
    assert fsio.unlink_beneath(root, REL) is True and not (root / REL).exists()
    assert fsio.unlink_beneath(root, REL) is False  # nothing there: nothing removed
    os.rmdir(root / ".claude")
    (root / ".claude").symlink_to(real_home / ".claude")
    with pytest.raises(OSError):
        fsio.unlink_beneath(root, REL)
    assert (real_home / REL).read_text() == LOGIN


def _race(monkeypatch, root: Path, real_home: Path) -> None:
    """Swap root/.claude for a symlink to the real home's .claude right after root is opened."""
    real_open = os.open
    fired = {"done": False}

    def racing_open(path, flags, *a, **kw):
        fd = real_open(path, flags, *a, **kw)
        if not fired["done"] and Path(str(path)) == root:
            fired["done"] = True
            target = root / ".claude"
            if target.is_dir() and not target.is_symlink():
                for p in target.iterdir():
                    p.chmod(0o600)
                    p.unlink()
                target.rmdir()
            target.symlink_to(real_home / ".claude")
        return fd

    monkeypatch.setattr(os, "open", racing_open)


def test_a_directory_swapped_for_a_symlink_after_the_checks_is_never_written_through(
    tmp_path, real_home, monkeypatch
):
    root = tmp_path / "lane"
    (root / ".claude").mkdir(parents=True)
    before = (real_home / REL).stat()
    _race(monkeypatch, root, real_home)
    with pytest.raises(OSError):
        fsio.write_beneath(root, REL, b"stale", mode=0o400)
    monkeypatch.undo()
    assert (real_home / REL).read_text() == LOGIN
    assert (real_home / REL).stat().st_ino == before.st_ino


def test_place_refuses_the_raced_home_as_an_auth_error(tmp_path, real_home, monkeypatch):
    lane = tmp_path / "lane"
    (lane / ".claude").mkdir(parents=True)
    _race(monkeypatch, lane, real_home)
    with pytest.raises(AU.AuthError):
        AU.place(lane, lane / "p", ("~/" + str(REL),), real_home)
    monkeypatch.undo()
    assert (real_home / REL).read_text() == LOGIN
    assert sorted(p.name for p in (real_home / ".claude").iterdir()) == [".credentials.json"]


def test_a_short_write_is_finished_not_installed_truncated(tmp_path, monkeypatch):
    root = tmp_path / "lane"
    root.mkdir()
    real_write = os.write
    monkeypatch.setattr(
        os, "write", lambda fd, buf: real_write(fd, bytes(buf[:3]))
    )  # 3 bytes a call
    fsio.write_beneath(root, REL, b"0123456789", mode=0o400)
    monkeypatch.undo()
    assert (root / REL).read_bytes() == b"0123456789"


def test_a_fifo_in_a_copys_place_is_not_removed(tmp_path):
    root = tmp_path / "lane"
    (root / ".claude").mkdir(parents=True)
    os.mkfifo(root / REL)
    with pytest.raises(fsio.NotRemoved):
        fsio.unlink_beneath(root, REL)
    assert (root / REL).exists()


def test_remove_keeps_a_special_entry_on_the_record(tmp_path, real_home):
    lane = tmp_path / "lane"
    private = lane / "p"
    AU.place(lane, private, ("~/" + str(REL),), real_home)
    os.chmod(lane / REL, 0o600)
    os.unlink(lane / REL)
    os.mkfifo(lane / REL)
    with pytest.raises(AU.AuthError, match="not removed"):
        AU.remove(lane, private)
    assert str(REL) in (private / AU.MANIFEST).read_text()


def test_a_raced_removal_keeps_the_entry_on_the_record(tmp_path, real_home, monkeypatch):
    lane = tmp_path / "lane"
    private = lane / "p"
    AU.place(lane, private, ("~/" + str(REL),), real_home)
    _race(monkeypatch, lane, real_home)  # .claude becomes a symlink to the real home mid-walk
    with pytest.raises(AU.AuthError, match="not removed"):
        AU.remove(lane, private)
    monkeypatch.undo()
    assert (real_home / REL).read_text() == LOGIN
    assert str(REL) in (private / AU.MANIFEST).read_text()


def test_the_copy_mode_is_exact_whatever_the_umask(tmp_path):
    """The FILE gets exactly its mode (fchmod after create); directories are made like any
    mkdir, 0700 less the umask, so they exist before the umask that would hide the file."""
    root = tmp_path / "lane"
    (root / REL.parent).mkdir(parents=True)
    old = os.umask(0o477)  # would take the owner's read bit off at create
    try:
        fsio.write_beneath(root, REL, b"x", mode=0o400)
    finally:
        os.umask(old)
    assert ((root / REL).stat().st_mode & 0o777) == 0o400 and (root / REL).read_bytes() == b"x"


def test_a_refused_directory_fsync_does_not_fail_an_installed_copy(tmp_path, monkeypatch):
    root = tmp_path / "lane"
    root.mkdir()
    real_fsync = os.fsync
    import stat as st

    def picky(fd):
        if st.S_ISDIR(os.fstat(fd).st_mode):
            raise OSError(22, "Invalid argument")  # a filesystem that refuses directory fsync
        return real_fsync(fd)

    monkeypatch.setattr(os, "fsync", picky)
    fsio.write_beneath(root, REL, b"ok", mode=0o400)
    monkeypatch.undo()
    assert (root / REL).read_bytes() == b"ok"


def test_a_leaf_that_becomes_a_directory_before_its_unlink_is_not_removed(tmp_path, monkeypatch):
    root = tmp_path / "lane"
    root.mkdir()
    fsio.write_beneath(root, REL, b"x", mode=0o400)
    real_stat = os.stat
    swapped = {"done": False}

    def racing_stat(path, *a, **kw):  # the stat saw a file; before removal it becomes a directory
        res = real_stat(path, *a, **kw)
        if (
            not swapped["done"]
            and Path(str(path)).name == REL.name
            and kw.get("dir_fd") is not None
        ):
            swapped["done"] = True
            (root / REL).chmod(0o600)
            (root / REL).unlink()
            (root / REL).mkdir()
        return res

    monkeypatch.setattr(os, "stat", racing_stat)
    with pytest.raises(fsio.NotRemoved):
        fsio.unlink_beneath(root, REL)
    monkeypatch.undo()
    assert (root / REL).is_dir()


def test_a_leaf_swapped_for_a_fifo_before_unlink_is_not_removed(tmp_path, real_home, monkeypatch):
    import stat as st

    lane = tmp_path / "lane"
    private = lane / "p"
    AU.place(lane, private, ("~/" + str(REL),), real_home)
    real_stat = os.stat
    swapped = {"done": False}

    def racing_stat(path, *a, **kw):
        res = real_stat(path, *a, **kw)
        if (
            not swapped["done"]
            and Path(str(path)).name == REL.name
            and kw.get("dir_fd") is not None
        ):
            swapped["done"] = True
            (lane / REL).chmod(0o600)
            (lane / REL).unlink()
            os.mkfifo(lane / REL)
        return res

    monkeypatch.setattr(os, "stat", racing_stat)
    with pytest.raises(AU.AuthError, match="not removed"):
        AU.remove(lane, private)
    monkeypatch.undo()
    assert st.S_ISFIFO((lane / REL).stat(follow_symlinks=False).st_mode)
    assert str(REL) in (private / AU.MANIFEST).read_text()


def test_a_leaf_swapped_for_a_socket_before_unlink_is_not_removed(tmp_path, monkeypatch):
    import socket
    import stat as st

    root = tmp_path / "lane"
    root.mkdir()
    fsio.write_beneath(root, REL, b"x", mode=0o400)
    real_stat = os.stat
    swapped = {"done": False}
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)

    def racing_stat(path, *a, **kw):
        res = real_stat(path, *a, **kw)
        if (
            not swapped["done"]
            and Path(str(path)).name == REL.name
            and kw.get("dir_fd") is not None
        ):
            swapped["done"] = True
            (root / REL).chmod(0o600)
            (root / REL).unlink()
            old_cwd = os.getcwd()
            try:
                os.chdir(root / REL.parent)
                sock.bind(REL.name)
            finally:
                os.chdir(old_cwd)
        return res

    try:
        monkeypatch.setattr(os, "stat", racing_stat)
        with pytest.raises(fsio.NotRemoved):
            fsio.unlink_beneath(root, REL)
        monkeypatch.undo()
        assert st.S_ISSOCK((root / REL).stat(follow_symlinks=False).st_mode)
    finally:
        sock.close()


def test_unlink_beneath_handles_long_filename_and_non_replacing_restore(tmp_path, monkeypatch):
    root = tmp_path / "lane"
    root.mkdir()
    long_name = "x" * 240
    (root / long_name).write_bytes(b"ok")
    assert fsio.unlink_beneath(root, long_name) is True
    assert not (root / long_name).exists()

    # If a writer publishes a fresh file while a swapped FIFO is in quarantine, restore must not overwrite it.
    (root / ".claude").mkdir(exist_ok=True)
    fsio.write_beneath(root, REL, b"old", mode=0o400)
    real_stat = os.stat
    stage = {"n": 0}

    def racing_stat(path, *a, **kw):
        res = real_stat(path, *a, **kw)
        if Path(str(path)).name == REL.name and kw.get("dir_fd") is not None:
            stage["n"] += 1
            if stage["n"] == 1:
                (root / REL).chmod(0o600)
                (root / REL).unlink()
                os.mkfifo(root / REL)
            elif stage["n"] == 2:
                (root / REL).write_bytes(b"fresh")
        return res

    monkeypatch.setattr(os, "stat", racing_stat)
    with pytest.raises(fsio.NotRemoved):
        fsio.unlink_beneath(root, REL)
    monkeypatch.undo()
    assert (root / REL).read_bytes() == b"fresh"


def test_directory_restore_does_not_overwrite_concurrent_directory(tmp_path, monkeypatch):
    root = tmp_path / "lane"
    (root / ".claude").mkdir(parents=True)
    fsio.write_beneath(root, REL, b"old", mode=0o400)
    real_stat = os.stat
    stage = {"n": 0}

    def racing_stat(path, *a, **kw):
        res = real_stat(path, *a, **kw)
        if Path(str(path)).name == REL.name and kw.get("dir_fd") is not None:
            stage["n"] += 1
            if stage["n"] == 1:
                (root / REL).chmod(0o600)
                (root / REL).unlink()
                (root / REL).mkdir()
                ((root / REL) / "quarantined").write_text("q")
            elif stage["n"] == 2:
                (root / REL).mkdir()
        return res

    monkeypatch.setattr(os, "stat", racing_stat)
    with pytest.raises(fsio.NotRemoved):
        fsio.unlink_beneath(root, REL)
    monkeypatch.undo()
    assert (root / REL).is_dir() and not ((root / REL) / "quarantined").exists()

    # Without renameat2 (_LIBC=None), directory restore leaves the entry in quarantine rather than
    # risking a replacing os.rename over a concurrent entry.
    import shutil

    shutil.rmtree(root / REL)
    fsio.write_beneath(root, REL, b"old", mode=0o400)
    stage["n"] = 0
    monkeypatch.setattr(fsio, "_LIBC", None)
    monkeypatch.setattr(os, "stat", racing_stat)
    with pytest.raises(fsio.NotRemoved) as exc_info:
        fsio.unlink_beneath(root, REL)
    monkeypatch.undo()
    assert exc_info.value.quarantined_in is not None
    assert (root / REL).is_dir() and not ((root / REL) / "quarantined").exists()
    assert (
        (root / REL.parent / exc_info.value.quarantined_in / REL.name) / "quarantined"
    ).read_text() == "q"


def test_unlink_beneath_succeeds_under_restrictive_umask(tmp_path):
    root = tmp_path / "lane"
    (root / REL.parent).mkdir(parents=True)
    fsio.write_beneath(root, REL, b"x", mode=0o400)
    old = os.umask(0o777)
    try:
        assert fsio.unlink_beneath(root, REL) is True
    finally:
        os.umask(old)
    assert not (root / REL).exists()


def test_remove_records_quarantined_entry_when_restore_blocked_by_replacement(
    tmp_path, real_home, monkeypatch
):
    lane = tmp_path / "lane"
    private = lane / "p"
    AU.place(lane, private, ("~/" + str(REL),), real_home)
    real_stat = os.stat
    stage = {"n": 0}

    def racing_stat(path, *a, **kw):
        res = real_stat(path, *a, **kw)
        if Path(str(path)).name == REL.name and kw.get("dir_fd") is not None:
            stage["n"] += 1
            if stage["n"] == 1:
                (lane / REL).chmod(0o600)
                (lane / REL).unlink()
                os.mkfifo(lane / REL)
            elif stage["n"] == 2:
                (lane / REL).write_bytes(b"fresh")
        return res

    monkeypatch.setattr(os, "stat", racing_stat)
    with pytest.raises(AU.AuthError, match=r"\.rm\."):
        AU.remove(lane, private)
    monkeypatch.undo()
    assert (lane / REL).read_bytes() == b"fresh"
    # Retry still sees the quarantined FIFO on the manifest and refuses to drop the manifest.
    with pytest.raises(AU.AuthError, match=r"\.rm\."):
        AU.remove(lane, private)
    assert (private / AU.MANIFEST).exists()
