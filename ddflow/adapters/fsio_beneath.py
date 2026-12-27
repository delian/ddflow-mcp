"""Writes and removals BENEATH a directory without following any symlink below it
(AA-lane-auth-fd-writes): every directory is opened relative to its parent's fd with O_NOFOLLOW,
so a directory swapped for a symlink between a check and a write is refused, never followed.
A lane's private home is the user: its agent owns that tree between launches."""

from __future__ import annotations

import contextlib
import ctypes
import errno
import json
import os
import secrets
import stat
from pathlib import Path
from typing import Any

from .digest import hasher
from .unreviewed import check_at

#: Bytes a whole-file read takes from a file that reports a smaller size and never reaches EOF.
_UNSIZED_READ_CEILING = 16 << 20
_RENAME_NOREPLACE = 1
_LIBC: Any = None
try:
    _libc = ctypes.CDLL(None, use_errno=True)
    if hasattr(_libc, "renameat2"):
        _libc.renameat2.argtypes = [
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_uint,
        ]
        _libc.renameat2.restype = ctypes.c_int
        _LIBC = _libc
except OSError:
    _LIBC = None


class NotRemoved(OSError):
    """An entry ``unlink_beneath`` will not remove: a directory, socket, FIFO or device in a
    file's place (only regular files and symlinks are removed)."""

    def __init__(self, *args: Any, quarantined_in: str | None = None) -> None:
        super().__init__(*args)
        self.quarantined_in = quarantined_in


_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
#: Only callers explicitly using execute-only traversal get O_PATH. Shared write_beneath keeps
#: its prior read requirement before any write/rename, including its durability semantics.
_EXEC_DIR_FLAGS = (
    getattr(os, "O_PATH", os.O_RDONLY)
    | os.O_DIRECTORY
    | os.O_NOFOLLOW
    | getattr(os, "O_CLOEXEC", 0)
)
_SYNC_DIR_FLAGS = _DIR_FLAGS


def open_folder(path: Path | str) -> int:
    """A descriptor that stays with this very folder: `write_beneath` takes it as its root."""
    return os.open(path, _DIR_FLAGS)


def _walk_beneath(
    root: Path | str | int,
    parts: tuple[str, ...],
    *,
    make: bool,
    mode: int = 0o700,
    flags: int = _DIR_FLAGS,
) -> int:
    """An fd of ``root``/``parts`` (directories), each opened RELATIVE to its parent's fd with
    O_NOFOLLOW: a component that is (or becomes) a symlink is ELOOP, never followed. ``make``
    creates missing components with the caller's mode through umask (private default 0700).
    The caller closes the returned fd."""
    fd = os.dup(root) if isinstance(root, int) else os.open(str(root), flags)
    try:
        for name in parts:
            if name in ("", ".", "..") or "/" in name:
                raise OSError(errno.EINVAL, f"not a plain path component: {name!r}")
            if make:
                with contextlib.suppress(FileExistsError):
                    os.mkdir(name, mode, dir_fd=fd)
            nxt = os.open(name, flags, dir_fd=fd)
            os.close(fd)
            fd = nxt
        return fd
    except BaseException:
        os.close(fd)
        raise


def write_beneath(
    root: Path | str | int,
    rel: Path | str,
    data: bytes,
    *,
    mode: int = 0o600,
    refuse_same: Any = None,
    new: bool = False,
) -> None:
    """Write ``data`` as ``root``/``rel`` without following any symlink below ``root``: every
    directory is opened relative to its parent's fd (O_NOFOLLOW), the file is created beside its
    final name in the SAME directory fd and renamed over it, so a directory swapped for a
    symlink mid-write is refused (ELOOP), never written through. An existing symlink or file in
    the final place is replaced as an entry (rename never follows it); a directory there is
    IsADirectoryError. ``refuse_same`` (an ``os.stat_result``): refuse when the final entry IS
    that file (same device and inode), so a hard link to the source is never replaced in place. ``new``: replace
    nothing at all (FileExistsError), whoever came first."""
    parts = Path(rel).parts
    if not parts or Path(rel).is_absolute():
        raise OSError(errno.EINVAL, f"not a relative path: {rel}")
    dfd = _walk_beneath(root, parts[:-1], make=True)
    name = parts[-1]
    tmp = f".{name}.{secrets.token_hex(6)}.tmp"
    try:
        with contextlib.suppress(FileNotFoundError):
            st = os.stat(name, dir_fd=dfd, follow_symlinks=False)
            if stat.S_ISDIR(st.st_mode):
                raise IsADirectoryError(errno.EISDIR, "a directory is in the file's place", name)
            same = refuse_same is not None and stat.S_ISREG(st.st_mode)
            if same and (st.st_dev, st.st_ino) == (refuse_same.st_dev, refuse_same.st_ino):
                raise FileExistsError(errno.EEXIST, "the file's place is the source itself", name)
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
        fd = os.open(tmp, flags, 0o600, dir_fd=dfd)
        try:
            view = memoryview(data)
            while view:  # write(2) may take a prefix (a full disk, a size limit): write it all
                n = os.write(fd, view)
                if n <= 0:
                    raise OSError(errno.EIO, "write wrote nothing", tmp)
                view = view[n:]
            os.fchmod(fd, mode)  # exactly ``mode``, whatever the umask took off at create
            os.fsync(fd)
        finally:
            os.close(fd)
        if new:
            os.link(tmp, name, src_dir_fd=dfd, dst_dir_fd=dfd, follow_symlinks=False)
            os.unlink(tmp, dir_fd=dfd)
        else:
            os.rename(tmp, name, src_dir_fd=dfd, dst_dir_fd=dfd)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp, dir_fd=dfd)
        os.close(dfd)
        raise
    with contextlib.suppress(OSError):  # best effort only where a readable dir cannot be synced
        sync_fd = os.open(".", _SYNC_DIR_FLAGS, dir_fd=dfd)
        try:
            os.fsync(sync_fd)  # real directory fsync: fsync(O_PATH) alone always fails on Linux
        finally:
            os.close(sync_fd)
    os.close(dfd)


def _restore_from_quarantine(dfd: int, qfd: int, qdir: str, name: str, is_dir: bool) -> str | None:
    """Restore ``name`` from ``qfd`` back to ``dfd`` without overwriting an entry that a
    concurrent writer may have placed at ``dfd/name`` in the meantime. Returns ``None`` if
    restored, or ``qdir`` if no atomic non-replacing restore succeeded and the entry stays in
    ``qdir``. Uses ``renameat2(RENAME_NOREPLACE)`` when supported, or ``os.link`` + ``os.unlink``
    for non-directories; never falls back to a replacing ``os.rename``."""
    if _LIBC is not None:
        check_at(dfd, name)
        rc = _LIBC.renameat2(qfd, os.fsencode(name), dfd, os.fsencode(name), _RENAME_NOREPLACE)
        if rc == 0:
            return None
        if ctypes.get_errno() == errno.EEXIST:
            return qdir
    if not is_dir:
        try:
            os.link(name, name, src_dir_fd=qfd, dst_dir_fd=dfd, follow_symlinks=False)
        except OSError:
            return qdir
        with contextlib.suppress(OSError):
            os.unlink(name, dir_fd=qfd)
        return None
    return qdir


def unlink_beneath(root: Path | str, rel: Path | str) -> bool:
    """Remove the entry ``root``/``rel`` without following any symlink below ``root`` (the
    directories are opened relative to their parents' fds with O_NOFOLLOW; unlink removes a
    symlink itself). False when there is nothing there. Only a regular file or a symlink is
    removed; anything else in its place (a directory, socket, FIFO, device) is ``NotRemoved``.

    The leaf is renamed into a 0700 quarantine directory in the same directory fd, validated
    there, and either unlinked or restored without overwriting any newly created entry before
    raising ``NotRemoved``. This closes the check-then-unlink race on the leaf path itself
    (POSIX ``unlinkat`` has no inode-type precondition against a same-UID watcher that enters
    the quarantine directory)."""
    parts = Path(rel).parts
    if not parts or Path(rel).is_absolute():
        raise OSError(errno.EINVAL, f"not a relative path: {rel}")
    try:
        dfd = _walk_beneath(root, parts[:-1], make=False)
    except FileNotFoundError:
        return False
    name = parts[-1]
    qdir = f".rm.{secrets.token_hex(6)}"
    try:
        st = os.stat(name, dir_fd=dfd, follow_symlinks=False)
        if not (stat.S_ISREG(st.st_mode) or stat.S_ISLNK(st.st_mode)):
            raise NotRemoved(errno.EEXIST, "not a file or symlink in the file's place", name)
        os.mkdir(qdir, 0o700, dir_fd=dfd)
        try:
            try:
                qfd = os.open(qdir, _DIR_FLAGS, dir_fd=dfd)
            except PermissionError:
                pfd = os.open(qdir, _EXEC_DIR_FLAGS, dir_fd=dfd)
                try:
                    Path(f"/proc/self/fd/{pfd}").chmod(0o700)
                finally:
                    os.close(pfd)
                qfd = os.open(qdir, _DIR_FLAGS, dir_fd=dfd)
        except BaseException:
            with contextlib.suppress(OSError):
                os.rmdir(qdir, dir_fd=dfd)
            raise
        moved = False
        is_dir = False
        quarantined_in: str | None = None
        try:
            os.rename(name, name, src_dir_fd=dfd, dst_dir_fd=qfd)
            moved = True
            qst = os.stat(name, dir_fd=qfd, follow_symlinks=False)
            is_dir = stat.S_ISDIR(qst.st_mode)
            if not (stat.S_ISREG(qst.st_mode) or stat.S_ISLNK(qst.st_mode)):
                quarantined_in = _restore_from_quarantine(dfd, qfd, qdir, name, is_dir)
                moved = False
                msg = (
                    f"not a file or symlink in the file's place (quarantined in {quarantined_in})"
                    if quarantined_in
                    else "not a file or symlink in the file's place"
                )
                raise NotRemoved(errno.EEXIST, msg, name, quarantined_in=quarantined_in)
            os.unlink(name, dir_fd=qfd)
            moved = False
        except (IsADirectoryError, PermissionError) as e:
            quarantined_in = (
                _restore_from_quarantine(dfd, qfd, qdir, name, is_dir) if moved else None
            )
            moved = False
            msg = (
                f"not a file or symlink in the file's place (quarantined in {quarantined_in})"
                if quarantined_in
                else "not a file or symlink in the file's place"
            )
            raise NotRemoved(e.errno, msg, name, quarantined_in=quarantined_in) from e
        finally:
            if moved:
                _restore_from_quarantine(dfd, qfd, qdir, name, is_dir)
            os.close(qfd)
            with contextlib.suppress(OSError):
                os.rmdir(qdir, dir_fd=dfd)
        return True
    except FileNotFoundError:
        return False
    finally:
        os.close(dfd)


# -- descriptor ops that never follow a symlink (the Fsio port re-exports them) -------------


def open_append_nofollow(path: Path | str, mode: int = 0o600) -> int:
    """A read-write O_APPEND descriptor that never follows a symlink (``OSError``); `close_fd` it."""
    return os.open(path, os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, mode)


def _read_nofollow(path: Path | str, start: int | None, n: int) -> tuple[bytes, int]:
    """(up to ``n`` bytes from ``start`` (None: the last ``n``), the size); no symlink, no FIFO block."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        size = os.fstat(fd).st_size
        at = max(0, size - max(0, n)) if start is None else start
        os.lseek(fd, at, os.SEEK_SET)
        chunks: list[bytes] = []
        left = min(max(0, n), size - at)
        while left > 0:
            got = os.read(fd, min(left, 1 << 16))
            if not got:
                break
            chunks.append(got)
            left -= len(got)
        return b"".join(chunks), size
    finally:
        os.close(fd)


def read_tail_nofollow(path: Path | str, n: int) -> tuple[bytes, int]:
    """(the last ``n`` bytes of ``path``, its size), without following a symlink."""
    return _read_nofollow(path, None, n)


def read_head_nofollow(path: Path | str, n: int) -> bytes:
    """The first ``n`` bytes of ``path``, without following a symlink."""
    return _read_nofollow(path, 0, n)[0]


def truncate_nofollow(path: Path | str, size: int) -> None:
    """Cut ``path`` to ``size`` bytes, never following a symlink."""
    fd = os.open(path, os.O_WRONLY | os.O_NOFOLLOW)
    try:
        os.ftruncate(fd, size)
    finally:
        os.close(fd)


def write_all(fd: int, data: bytes) -> int:
    """Write all of ``data`` to ``fd``; the bytes written."""
    done = 0
    while done < len(data):
        n = os.write(fd, data[done:])
        if n <= 0:
            break
        done += n
    return done


def append_line(path: Path | str, line: str) -> None:
    """One whole line appended to an O_APPEND descriptor (parents created); a short write is
    retried so a torn tail cannot glue onto the next line."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_APPEND | os.O_CREAT | os.O_WRONLY, 0o644)
    try:
        write_all(fd, (line + "\n").encode("utf-8"))
    finally:
        os.close(fd)


def fd_size(fd: int) -> int:
    return os.fstat(fd).st_size


def close_fd(fd: int) -> None:
    """Close ``fd``, ignoring one already closed."""
    with contextlib.suppress(OSError):
        os.close(fd)


@contextlib.contextmanager
def _opened_regular(path: Path | str, parents):
    """Open one regular file with caller-supplied verified-parent operations."""
    safe_parent, verify_parent = parents
    dfd, name, identity = safe_parent(path, make=False)
    fd = None
    try:
        verify_parent(path, identity)
        fd = os.open(
            name,
            os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0),
            dir_fd=dfd,
        )
        opened = os.fstat(fd)
        if not stat.S_ISREG(opened.st_mode):
            yield None
            return
        yield dfd, fd, name, identity, opened, verify_parent
    finally:
        if fd is not None:
            os.close(fd)
        os.close(dfd)


def _digest_open_fd(fd: int, upto: int) -> str | None:
    """Hash exactly ``upto`` bytes from the already verified regular-file descriptor."""
    digest = hasher()
    remaining = upto
    while remaining:
        chunk = os.read(fd, min(1 << 20, remaining))
        if not chunk:
            return None
        digest.update(chunk)
        remaining -= len(chunk)
    return digest.hexdigest()


def _digest_to_eof(fd: int, budget: int) -> tuple[str, int] | None:
    """(SHA-256, byte count) of what the descriptor really holds, read to EOF; None past ``budget``.

    ``st_size`` is no guide to the content: procfs reports 0 and sysfs 4096."""
    digest = hasher()
    total = 0
    while True:
        chunk = os.read(fd, min(1 << 20, budget + 1 - total))
        if not chunk:
            return digest.hexdigest(), total
        total += len(chunk)
        if total > budget:
            return None
        digest.update(chunk)


def read_regular_file_nofollow(
    path: Path | str, parents, *, limit: int | None = None
) -> bytes | None:
    """Read a regular file beneath a caller-verified parent, with an optional byte cap."""
    if limit is not None and limit < 0:
        raise ValueError("read limit must be non-negative")
    try:
        with _opened_regular(path, parents) as opened:
            if opened is None:
                return None
            dfd, fd, name, identity, observation, verify_parent = opened
            chunks = []
            # No cap given: read to EOF as the unbounded read always did, but never more than the
            # observed size plus this slack, so a never-ending file (procfs, st_size 0) ends; a file
            # that still has bytes at that point is not a whole-file read: no match.
            remaining = observation.st_size + _UNSIZED_READ_CEILING if limit is None else limit
            while remaining is None or remaining > 0:
                maximum = 1 << 20 if remaining is None else min(1 << 20, remaining)
                chunk = os.read(fd, maximum)
                if not chunk:
                    break
                chunks.append(chunk)
                if remaining is not None:
                    remaining -= len(chunk)
            if limit is None and remaining == 0 and os.read(fd, 1):
                return None  # more bytes than the budget: not a whole-file read
            current = os.stat(name, dir_fd=dfd, follow_symlinks=False)
            if (current.st_dev, current.st_ino) != (
                observation.st_dev,
                observation.st_ino,
            ):
                return None
            verify_parent(path, identity)
            return b"".join(chunks)
    except OSError:
        return None


def digest_regular_file_nofollow(path: Path | str, parents, *, upto: int) -> str | None:
    """SHA-256 of a bounded prefix of one regular file beneath a verified parent."""
    if upto < 0:
        raise ValueError("digest prefix must be non-negative")
    try:
        with _opened_regular(path, parents) as opened:
            if opened is None:
                return None
            dfd, fd, name, identity, observation, verify_parent = opened
            digest_value = _digest_open_fd(fd, upto)
            current = os.stat(name, dir_fd=dfd, follow_symlinks=False)
            if (current.st_dev, current.st_ino) != (
                observation.st_dev,
                observation.st_ino,
            ):
                return None
            verify_parent(path, identity)
            return digest_value
    except OSError:
        return None


def regular_file_token_nofollow(path: Path | str, parents, *, upto: int | None = None):
    """Return regular-file identity, with bounded exact hashing when requested."""
    if upto is not None and (type(upto) is not int or upto < 0):
        return None
    try:
        with _opened_regular(path, parents) as opened:
            if opened is None:
                return None
            dfd, fd, name, identity, observation, verify_parent = opened
            exact = upto is not None and observation.st_size <= upto
            content = _digest_to_eof(fd, upto) if exact else None
            if exact and content is None:
                return None
            # Checked after the hash: a path replaced, or a file rewritten, meanwhile is no match.
            current = os.stat(name, dir_fd=dfd, follow_symlinks=False)
            verify_parent(path, identity)
            if any(
                getattr(current, field) != getattr(observation, field)
                for field in ("st_dev", "st_ino", "st_size", "st_mtime_ns", "st_ctime_ns")
            ):
                return None
            kind = (observation.st_dev, observation.st_ino, observation.st_mode)
            if content is not None:
                digest, size = content
                return (*kind, size, digest)
            return (*kind, observation.st_size, observation.st_mtime_ns, observation.st_ctime_ns)
    except OSError:
        return None


def encode_json_bounded(value: Any, *, limit: int, sort_keys: bool = False) -> str | None:
    """Encode JSON incrementally, or return None before exceeding a finite byte budget."""
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 0:
        raise ValueError("JSON byte limit must be a non-negative integer")
    chunks: list[str] = []
    size = 0
    try:
        encoder = json.JSONEncoder(ensure_ascii=True, sort_keys=sort_keys)
        for chunk in encoder.iterencode(value):
            size += len(chunk.encode("utf-8"))
            if size > limit:
                return None
            chunks.append(chunk)
    except (TypeError, ValueError, RecursionError) as exc:
        raise ValueError("value is not JSON-serializable") from exc
    return "".join(chunks)
