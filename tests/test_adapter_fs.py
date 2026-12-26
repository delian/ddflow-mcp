"""The `Fs` port: the default adapter's behaviour and the fake's (CONFORMANCE)."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from ddflow.adapters import fs as F
from ddflow.adapters import proc as PROC
from ddflow.adapters.fakes import FAKES
from ddflow.adapters.fakes.fs import FakeFs
from ddflow.adapters.fs import Fs
from ddflow.infra import fsio


class _Disk:
    """The real adapter over a tmp dir, with the same read helpers the fake has."""

    def __init__(self, root: Path) -> None:
        self.root, self.fs = root, F.LocalFs()

    def __getattr__(self, name: str):
        return getattr(self.fs, name)

    def put(self, rel: str, data: bytes) -> str:
        p = self.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
        return str(p)

    def path(self, rel: str) -> str:
        return str(self.root / rel)

    def read(self, rel: str) -> bytes | None:
        p = self.root / rel
        return p.read_bytes() if p.is_file() else None

    def exists_dir(self, rel: str) -> bool:
        return (self.root / rel).is_dir()


class _Mem:
    def __init__(self, fs: FakeFs | None = None) -> None:
        self.fs = fs or FakeFs()

    def __getattr__(self, name: str):
        return getattr(self.fs, name)

    def put(self, rel: str, data: bytes) -> str:
        self.fs.files[f"/m/{rel}"] = data
        return f"/m/{rel}"

    def path(self, rel: str) -> str:
        return f"/m/{rel}"

    def read(self, rel: str) -> bytes | None:
        return self.fs.files.get(f"/m/{rel}")

    def exists_dir(self, rel: str) -> bool:
        return self.fs.is_dir(f"/m/{rel}")


def fs_conformance(adapter) -> None:
    """What every Fs does, real or fake (the harness adds put/read over the adapter)."""
    h = _Mem(adapter) if isinstance(adapter, FakeFs) else adapter
    a = h.put("a/one.txt", b"1")
    h.put("a/sub/two.txt", b"2")
    h.copy_file(a, h.path("copy.txt"))
    assert h.read("copy.txt") == b"1" and h.read("a/one.txt") == b"1"
    h.copy_tree(h.path("a"), h.path("b"))
    assert h.read("b/sub/two.txt") == b"2"
    with pytest.raises(FileExistsError):
        h.copy_tree(h.path("a"), h.path("b"))
    h.copy_tree(h.path("a"), h.path("b"), dirs_exist_ok=True)
    h.move(h.path("copy.txt"), h.path("moved.txt"))
    assert h.read("moved.txt") == b"1" and h.read("copy.txt") is None
    h.replace_path(h.path("moved.txt"), h.path("a/one.txt"))
    assert h.read("a/one.txt") == b"1" and h.read("moved.txt") is None
    h.rmtree(h.path("b"))
    assert not h.exists_dir("b")
    h.rmtree(h.path("b"))  # missing: ignored by default
    with pytest.raises(FileNotFoundError):
        h.rmtree(h.path("b"), ignore_errors=False)
    with pytest.raises(FileNotFoundError):
        h.copy_file(h.path("nope"), h.path("x"))
    # ADP-fs-fake-parity: a same-path move is a no-op for a file and for a directory,
    # and copy_tree into its own subtree with dirs_exist_ok=True returns rather than
    # raising — shutil's snapshot copy lands one level deep, so both adapters must
    # agree on a NESTED source, not one small tree.
    h.put("self/one.txt", b"1")
    h.put("self/sub/two.txt", b"2")
    h.move(h.path("self"), h.path("self"))  # move(dir, same dir) -> no-op
    h.move(h.path("self/one.txt"), h.path("self/one.txt"))  # move(file, same file) -> no-op
    assert h.read("self/one.txt") == b"1" and h.read("self/sub/two.txt") == b"2"
    h.copy_tree(h.path("self"), h.path("self/sub"), dirs_exist_ok=True)
    assert h.read("self/one.txt") == b"1" and h.read("self/sub/two.txt") == b"2"
    assert h.read("self/sub/one.txt") == b"1" and h.read("self/sub/sub/two.txt") == b"2"


def _real(monkeypatch) -> _Disk:
    root = fsio.unused_dir("fs-conf-")
    root.mkdir()
    return _Disk(root)


CONFORMANCE = {"Fs": {"real": _real, "cases": fs_conformance}}


def test_the_adapter_and_the_fake_satisfy_the_port():
    assert isinstance(F.LocalFs(), Fs) and isinstance(FakeFs(), Fs)
    assert FAKES["Fs"] is FakeFs and isinstance(F.DEFAULT, F.LocalFs)


def test_cwd_is_injectable_and_the_real_adapter_reads_the_process(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert F.LocalFs().cwd() == tmp_path
    assert FakeFs(cwd="/fake/worktree").cwd() == Path("/fake/worktree")
    with pytest.raises(FileNotFoundError):
        FakeFs(cwd_error=FileNotFoundError("deleted")).cwd()


def test_real_adapter_conforms(tmp_path):
    fs_conformance(_Disk(tmp_path))


def test_fake_conforms():
    fs_conformance(_Mem())


def test_regular_file_read_honors_cap_without_changing_default(tmp_path):
    target = tmp_path / "marker.json"
    target.write_bytes(b"a" * 5000)

    assert F.read_regular_file_nofollow(target, limit=4097) == b"a" * 4097
    assert F.read_regular_file_nofollow(target) == b"a" * 5000
    assert F.read_regular_file_nofollow(target, limit=0) == b""
    with pytest.raises(ValueError, match="non-negative"):
        F.read_regular_file_nofollow(target, limit=-1)


def test_prefix_digest_is_bounded_nofollow_and_rejects_short_reads(tmp_path):
    from ddflow.adapters.digest import hasher

    target = tmp_path / "shard.jsonl"
    target.write_bytes(b"a" * 5000 + b"tail")
    assert F.digest_regular_file_nofollow(target, upto=4097) == hasher(b"a" * 4097).hexdigest()
    assert (
        F.digest_regular_file_nofollow(target, upto=5004) == hasher(target.read_bytes()).hexdigest()
    )
    assert F.digest_regular_file_nofollow(target, upto=5005) is None
    assert fsio.digest_regular_file_nofollow(target, upto=4) == hasher(b"aaaa").hexdigest()
    with pytest.raises(ValueError, match="non-negative"):
        F.digest_regular_file_nofollow(target, upto=-1)
    link = tmp_path / "substituted.jsonl"
    try:
        link.symlink_to(target)
    except OSError:
        pytest.skip("cannot create symlinks on this platform")
    assert F.digest_regular_file_nofollow(link, upto=4) is None


def test_regular_file_token_rejects_special_files_and_observes_rewrites(tmp_path):
    target = tmp_path / 'quote "-\N{ROCKET}.jsonl'
    target.write_bytes(b"false")
    before = F.regular_file_token_nofollow(target, upto=64)
    assert before is not None
    assert F.regular_file_token_nofollow(target, upto=64) == before
    assert fsio.regular_file_token_nofollow(target, upto=64) == before
    target.write_bytes(b"true ")
    assert F.regular_file_token_nofollow(target, upto=64) != before
    assert F.regular_file_token_nofollow(tmp_path / "missing") is None
    assert F.regular_file_token_nofollow(tmp_path) is None

    link = tmp_path / "substituted"
    try:
        link.symlink_to(target)
    except OSError:
        pytest.skip("cannot create symlinks on this platform")
    assert F.regular_file_token_nofollow(link) is None
    fifo = tmp_path / "events.fifo"
    try:
        PROC.run(["mkfifo", str(fifo)], check=True)
    except OSError:
        pytest.skip("FIFO creation is not supported by this process port")
    except Exception as error:
        if type(error).__name__ != "CalledProcessError":
            raise
        pytest.skip("FIFO creation exited unsuccessfully on this platform")
    if not fifo.exists():
        pytest.skip("FIFO is unsupported on this process port")
    assert F.regular_file_token_nofollow(fifo) is None


def test_fake_records_calls_and_moves_directories():
    f = FakeFs({"/r/x/a": b"A", "/r/x/b/c": b"C"})
    f.move("/r/x", "/r/y")
    assert f.files == {"/r/y/a": b"A", "/r/y/b/c": b"C"}
    assert f.calls == [("move", "/r/x", "/r/y")]


def test_fsio_path_operations_go_through_the_one_adapter(monkeypatch, tmp_path):
    fake = FakeFs({"/s/f": b"1", "/s/d/g": b"2"})
    monkeypatch.setattr(F, "DEFAULT", fake)
    fake.mkdir("/t")  # copy_file now requires an existing parent, like shutil.copy2
    fake.calls.clear()  # the mkdir is setup, not an fsio-port call
    fsio.copy_file("/s/f", "/t/f")
    fsio.copy_tree("/s/d", "/t/d")
    fsio.move("/s/f", "/t/m")
    fsio.rmtree("/s/d")
    fsio.replace_path("/t/m", "/t/n")
    assert [c[0] for c in fake.calls] == [
        "copy_file",
        "copy_tree",
        "move",
        "rmtree",
        "replace_path",
    ]


def test_fsio_real_roundtrip(tmp_path):
    (tmp_path / "d").mkdir()
    (tmp_path / "d" / "f").write_text("x")
    fsio.copy_tree(tmp_path / "d", tmp_path / "e")
    fsio.move(tmp_path / "e", tmp_path / "g")
    assert (tmp_path / "g" / "f").read_text() == "x"
    fsio.rmtree(tmp_path / "g")
    assert not (tmp_path / "g").exists()


def test_fake_copy_file_mirrors_local_on_directories_and_parents():
    # copy_file onto an existing directory copies INTO it (shutil.copy2), not at the path
    f = FakeFs({"/src/f": b"1"})
    f.mkdir("/dst")
    f.copy_file("/src/f", "/dst")
    assert "/dst" not in f.files and f.files["/dst/f"] == b"1"
    # copying a file onto itself is not silent: shutil raises SameFileError
    with pytest.raises(shutil.SameFileError):
        FakeFs({"/f": b"1"}).copy_file("/f", "/f")
    # a missing parent is refused, not invented
    with pytest.raises(FileNotFoundError):
        FakeFs({"/src/f": b"1"}).copy_file("/src/f", "/no/parent/f")
    # a parent that is a file, not a directory, is refused like the real adapters
    with pytest.raises(NotADirectoryError):
        FakeFs({"/src/f": b"1", "/p": b"x"}).copy_file("/src/f", "/p/child")
    # a destination directory that already holds that name as a sub-directory is refused
    f2 = FakeFs({"/f": b"1"})
    f2.mkdir("/dst")
    f2.mkdir("/dst/f")
    with pytest.raises(IsADirectoryError):
        f2.copy_file("/f", "/dst")


def test_fake_move_mirrors_local_on_parents_and_self():
    # a missing parent is refused
    with pytest.raises(FileNotFoundError):
        FakeFs({"/src/f": b"1"}).move("/src/f", "/no/parent/f")
    # move(x, x) is a no-op, like shutil.move
    f = FakeFs({"/f": b"1"})
    f.move("/f", "/f")
    assert f.files == {"/f": b"1"}
    # a directory onto itself is a no-op too, like shutil.move's os.rename shortcut
    d2d = FakeFs({"/a/f": b"1"})
    d2d.move("/a", "/a")
    assert d2d.files == {"/a/f": b"1"}
    # moving a directory into its own subtree is refused, like shutil.move
    with pytest.raises(shutil.Error):
        FakeFs({"/a/f": b"1"}).move("/a", "/a/b")
    # a descendant that is also an existing file is the ancestor guard, not the
    # directory-over-file refusal, so it is shutil.Error, not FileExistsError
    with pytest.raises(shutil.Error):
        FakeFs({"/a/f": b"1"}).move("/a", "/a/f")
    # into a deeper descendant is refused even if the middle component is missing
    # (shutil.Error, which shutil.move raises for a directory into itself)
    with pytest.raises(shutil.Error):
        FakeFs({"/a/f": b"1"}).move("/a", "/a/missing/new")
    # to a missing NON-descendant parent a directory relocates (shutil.move copytree)
    m = FakeFs({"/a/f": b"1"})
    m.move("/a", "/missing/a")
    assert m.files == {"/missing/a/f": b"1"}
    # an empty directory's missing ancestors are recorded, like copytree's makedirs
    e = FakeFs()
    e.mkdir("/a")
    e.move("/a", "/missing/a")
    assert e.is_dir("/missing") and e.is_dir("/missing/a")


def test_fake_replace_path_mirrors_local_on_directories():
    # replacing (renaming) a directory works
    f = FakeFs({"/dir/f": b"1"})
    f.replace_path("/dir", "/renamed")
    assert f.files == {"/renamed/f": b"1"} and not f.is_dir("/dir") and f.is_dir("/renamed")
    # renaming an empty top-level directory is not refused as a "missing root parent"
    e = FakeFs()
    e.mkdir("/a")
    e.replace_path("/a", "/b")
    assert e.is_dir("/b") and not e.is_dir("/a")
    # a file over an existing directory is refused, like os.replace
    f2 = FakeFs({"/f": b"1"})
    f2.mkdir("/d")
    f2.files["/d/keep"] = b"k"
    with pytest.raises(IsADirectoryError):
        f2.replace_path("/f", "/d")
    # a directory over an existing file is refused, like os.replace
    f3 = FakeFs({"/file": b"x"})
    f3.mkdir("/dir")
    f3.files["/dir/inner"] = b"i"
    with pytest.raises(NotADirectoryError):
        f3.replace_path("/dir", "/file")
    # a directory into its own descendant is refused, like os.replace (a bare
    # OSError: Python has no subclass for EINVAL)
    with pytest.raises(OSError) as _exc:
        FakeFs({"/a/f": b"1"}).replace_path("/a", "/a/child")
    assert type(_exc.value) is OSError
    # a descendant that is also an existing file is the ancestor guard (EINVAL),
    # not the file-over-directory guard, so it is OSError, not NotADirectoryError
    with pytest.raises(OSError) as _exc2:
        FakeFs({"/a/f": b"1"}).replace_path("/a", "/a/f")
    assert type(_exc2.value) is OSError
    # a missing middle component under the source is ENOENT, not EINVAL
    with pytest.raises(FileNotFoundError):
        FakeFs({"/a/f": b"1"}).replace_path("/a", "/a/missing/child")
    # the filesystem root is refused, like move/copy_tree/rmtree
    with pytest.raises(ValueError):
        FakeFs({"/f": b"1"}).replace_path("/", "/new")


def test_fake_mirrors_shutil_on_directories():
    f = FakeFs({"/a/f": b"1", "/file": b"x", "/dst": b"old"})
    f.mkdir("/a/empty")
    with pytest.raises(FileExistsError):
        f.copy_tree("/a", "/dst")  # destination is a file
    f.copy_tree("/a", "/c")
    assert f.is_dir("/c/empty") and f.files["/c/f"] == b"1"
    f.move("/file", "/c")  # into an existing directory
    assert f.files["/c/file"] == b"x"
    f.move("/a", "/z")
    assert not f.is_dir("/a/empty") and f.is_dir("/z/empty")
    f.files["/c/g"] = b"g"
    f.mkdir("/dd")
    f.files["/dd/g"] = b"old"
    with pytest.raises(shutil.Error):
        f.move("/dd/g", "/dd")  # shutil.move refuses: the target name exists
    with pytest.raises(shutil.Error):
        f.move("/c/g", "/dd")  # the name is taken inside the directory
    with pytest.raises(FileExistsError):
        f.move("/z", "/dst")  # a directory over a file
    f.copy_tree("/z", "/z/sub", dirs_exist_ok=True)  # its own subtree: shutil returns
    assert f.files["/z/sub/f"] == b"1" and f.is_dir("/z/sub/empty")
    # a directory onto itself is a no-op (no file to copy onto itself), like
    # shutil.copytree(s, s, dirs_exist_ok=True)
    e2 = FakeFs()
    e2.mkdir("/z")
    e2.mkdir("/z/empty")
    e2.copy_tree("/z", "/z", dirs_exist_ok=True)
    assert e2.is_dir("/z") and e2.is_dir("/z/empty")
    # ... but a file under it would copy onto itself, refused like shutil.Error
    with pytest.raises(shutil.Error):
        FakeFs({"/w/f": b"1"}).copy_tree("/w", "/w", dirs_exist_ok=True)
    for call in (lambda: f.rmtree("/"), lambda: f.copy_tree("/", "/x"), lambda: f.move("/", "/x")):
        with pytest.raises(ValueError):
            call()


def test_scan_files_lists_matching_files_by_relative_path_and_skips_pycache(tmp_path):
    (tmp_path / "pkg" / "__pycache__").mkdir(parents=True)
    (tmp_path / "pkg" / "a.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "pkg" / "b.txt").write_text("no", encoding="utf-8")
    (tmp_path / "pkg" / "__pycache__" / "c.py").write_text("y", encoding="utf-8")
    (tmp_path / "top.py").write_text("z = 22\n", encoding="utf-8")
    got = F.scan_files(tmp_path, ".py", 100)
    assert sorted(got) == ["pkg/a.py", "top.py"]
    mtime_ns, size = got["top.py"]
    assert size == 7 and mtime_ns == (tmp_path / "top.py").stat().st_mtime_ns


def test_scan_files_stops_at_its_limit_and_tolerates_a_missing_root(tmp_path):
    for n in range(5):
        (tmp_path / f"f{n}.py").write_text("", encoding="utf-8")
    assert len(F.scan_files(tmp_path, ".py", 3)) == 3
    assert F.scan_files(tmp_path / "gone", ".py", 3) == {}


def test_unbounded_read_goes_to_eof_not_to_the_observed_size():
    """A file whose `st_size` is 0 yet has content (procfs) reads whole when no cap is given."""
    proc = Path("/proc/version")
    if not proc.exists():
        pytest.skip("no procfs")
    assert F.read_regular_file_nofollow(proc) == proc.read_bytes()


def test_whole_file_read_is_complete_or_nothing_at_the_slack_ceiling(tmp_path, monkeypatch):
    f = tmp_path / "f"
    f.write_bytes(b"x" * 50)
    monkeypatch.setattr("ddflow.adapters.fsio_beneath._UNSIZED_READ_CEILING", 0)
    assert F.read_regular_file_nofollow(f) == b"x" * 50  # exactly st_size: EOF reached, complete
    from ddflow.adapters import fsio_beneath as FB

    real_read = FB.os.read
    grown = {"done": False}

    def read_then_grow(fd, n):
        out = real_read(fd, n)
        if out and not grown["done"]:
            grown["done"] = True
            with f.open("ab") as fh:  # the file grows after it was sized
                fh.write(b"more")
        return out

    monkeypatch.setattr("ddflow.adapters.fsio_beneath.os.read", read_then_grow)
    assert F.read_regular_file_nofollow(f) is None  # more bytes than the budget: not a whole read


def test_whole_file_read_of_a_file_smaller_than_its_reported_size(monkeypatch):
    """sysfs files report st_size 4096 and hold a few bytes: the read is whole, not no-match."""
    sysfs = Path("/sys/devices/system/cpu/online")
    if not sysfs.exists():
        pytest.skip("no sysfs")
    assert F.read_regular_file_nofollow(sysfs) == sysfs.read_bytes()


def _report_size(monkeypatch, target: Path, size: int) -> None:
    """Make stat report ``size`` for ``target`` alone, as procfs (0) and sysfs (4096) do."""
    from types import SimpleNamespace

    from ddflow.adapters import fsio_beneath as FB

    real_fstat, real_stat = FB.os.fstat, FB.os.stat
    inode = real_stat(target).st_ino

    def reported(st):
        if st.st_ino != inode:
            return st
        fields = {name: getattr(st, name) for name in dir(st) if name.startswith("st_")}
        return SimpleNamespace(**{**fields, "st_size": size})

    monkeypatch.setattr(FB.os, "fstat", lambda fd: reported(real_fstat(fd)))
    monkeypatch.setattr(FB.os, "stat", lambda *a, **kw: reported(real_stat(*a, **kw)))


def test_exact_token_of_a_zero_sized_file_covers_its_readable_content(tmp_path, monkeypatch):
    target = tmp_path / "f"
    target.write_bytes(b"first")
    _report_size(monkeypatch, target, 0)
    before = F.regular_file_token_nofollow(target, upto=64)
    assert before is not None and before[3] == 5
    assert before[4] == F.digest_regular_file_nofollow(target, upto=5)
    target.write_bytes(b"other")
    assert F.regular_file_token_nofollow(target, upto=64) != before
    assert F.regular_file_token_nofollow(target, upto=5) is not None
    assert F.regular_file_token_nofollow(target, upto=4) is None  # content over the budget


def test_exact_token_of_a_file_shorter_than_its_reported_size(tmp_path, monkeypatch):
    target = tmp_path / "f"
    target.write_bytes(b"short")
    _report_size(monkeypatch, target, 4096)
    token = F.regular_file_token_nofollow(target, upto=8192)
    assert token is not None and token[3] == 5
    assert token[4] == F.digest_regular_file_nofollow(target, upto=5)


def test_exact_token_is_no_match_when_the_read_fails(tmp_path, monkeypatch):
    target = tmp_path / "f"
    target.write_bytes(b"x")

    def fail(fd, n):
        raise OSError("read failed")

    monkeypatch.setattr("ddflow.adapters.fsio_beneath.os.read", fail)
    assert F.regular_file_token_nofollow(target, upto=8) is None


def test_fs_structures_is_the_adapters_own_facades_not_a_second_set():
    from ddflow.adapters import fs_structures

    for name in fs_structures.__all__:
        assert getattr(fs_structures, name) is getattr(F, name)


def test_token_is_no_match_when_the_path_is_replaced_while_hashing(tmp_path, monkeypatch):
    from ddflow.adapters import fsio_beneath as FB

    target, other = tmp_path / "f", tmp_path / "g"
    target.write_bytes(b"old")
    other.write_bytes(b"new")
    real_read = FB.os.read

    def replace_then_read(fd, n):
        if other.exists():
            other.replace(target)
        return real_read(fd, n)

    monkeypatch.setattr(FB.os, "read", replace_then_read)
    assert F.regular_file_token_nofollow(target, upto=64) is None


@pytest.mark.parametrize("upto", [64, 2])  # the hashed token, and the metadata-only one
def test_token_is_no_match_when_the_file_is_rewritten_in_place_meanwhile(
    tmp_path, monkeypatch, upto
):
    from ddflow.adapters import fsio_beneath as FB

    target = tmp_path / "f"
    target.write_bytes(b"old")
    real_stat = FB.os.stat

    def rewrite_then_stat(path, *args, **kwargs):
        if path == "f":  # the closing identity check, after the fstat and any hashing
            target.write_bytes(b"rewritten")
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(FB.os, "stat", rewrite_then_stat)
    assert F.regular_file_token_nofollow(target, upto=upto) is None


@pytest.mark.parametrize("kind", ["disk", "fake"])
def test_chdir_moves_into_a_directory_and_nowhere_else(tmp_path, monkeypatch, kind):
    monkeypatch.chdir(tmp_path)  # and back afterwards
    box = _Disk(tmp_path) if kind == "disk" else _Mem()
    file = box.put("d/file", b"x")
    for wrong, error in ((file, NotADirectoryError), (box.path("gone"), FileNotFoundError)):
        with pytest.raises(error) as got:
            box.fs.chdir(wrong)
        assert got.value.strerror
    box.fs.chdir(box.path("d"))
    assert box.fs.cwd() == Path(box.path("d"))
