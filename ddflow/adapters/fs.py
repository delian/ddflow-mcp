"""The `Fs` port: copy, move, remove-tree and atomic rename of paths.

`shutil` is imported here and nowhere else once the call sites move in (AU-fs-sweep); the
`fsio-home` import contract only lets the sites that still import it shrink. Atomic text
writes, temporary files and locks stay in `ddflow.infra.fsio` (the `Fsio` port), which calls
this adapter for the path operations: one implementation per function (r-adapters).
"""

from __future__ import annotations

import contextlib
import errno
import json
import os
import secrets
import shutil
import stat
import sys
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from . import proc as P
from .digest import hasher
from .fsio_beneath import _EXEC_DIR_FLAGS, _walk_beneath
from .ports import port

#: Re-exported so `FakeFs` raises the exact exceptions `LocalFs` raises (via `shutil`)
#: without importing `shutil` itself: the `fsio-home` contract keeps `shutil` in this one
#: module, D-adapters-answers).
Error = shutil.Error
SameFileError = shutil.SameFileError


@port
@runtime_checkable
class Fs(Protocol):
    """Path operations on a file tree.

    Home: `ddflow.adapters.fs` (callers reach it through `ddflow.infra.fsio`). Single adapter.
    """

    def copy_file(self, src: Path | str, dst: Path | str) -> None:
        """Copy the file `src` to `dst` with its metadata (like `shutil.copy2`)."""

    def copy_tree(self, src: Path | str, dst: Path | str, *, dirs_exist_ok: bool = False) -> None:
        """Copy the directory tree `src` to `dst`."""

    def move(self, src: Path | str, dst: Path | str) -> None:
        """Move `src` to `dst`, across filesystems if need be (like `shutil.move`)."""

    def rmtree(self, path: Path | str, *, ignore_errors: bool = True) -> None:
        """Remove the directory tree at `path`; errors are ignored by default."""

    def replace_path(self, src: Path | str, dst: Path | str) -> None:
        """Rename `src` over `dst` atomically (same filesystem), like `os.replace`."""


class LocalFs:
    """The default `Fs`: the real filesystem through `shutil` and `os`."""

    def copy_file(self, src: Path | str, dst: Path | str) -> None:
        shutil.copy2(src, dst)

    def copy_tree(self, src: Path | str, dst: Path | str, *, dirs_exist_ok: bool = False) -> None:
        shutil.copytree(src, dst, dirs_exist_ok=dirs_exist_ok)

    def move(self, src: Path | str, dst: Path | str) -> None:
        shutil.move(src, dst)

    def rmtree(self, path: Path | str, *, ignore_errors: bool = True) -> None:
        shutil.rmtree(path, ignore_errors=ignore_errors)

    def replace_path(self, src: Path | str, dst: Path | str) -> None:
        Path(src).replace(dst)


#: The shared default instance.
DEFAULT: Fs = LocalFs()


def which(cmd: str) -> str | None:
    """The first executable named ``cmd`` on ``PATH`` (``shutil.which``), or ``None``.

    ``shutil.which`` is a ``shutil`` function, so it lives here -- the ``fsio-home``
    import contract keeps ``shutil`` in this one module -- and callers reach it through
    this adapter rather than importing ``shutil`` directly.
    """
    return shutil.which(cmd)


def read_link_bytes(path: Path | str) -> bytes:
    """The link's literal target bytes, including './' and non-UTF-8 octets.

    pathlib.readlink normalizes its return into a Path; os.readlink is the raw observation.
    """
    return os.fsencode(os.readlink(path))


def _safe_parent(
    path: Path | str, *, make: bool, mode: int = 0o777
) -> tuple[int, str, os.stat_result]:
    """Open a final path's no-follow parent and return its fd, leaf name and identity."""
    p = Path(path)
    if not p.name or p.name in {".", ".."}:
        raise OSError(f"not a file path: {p}")
    absolute = p.is_absolute()
    root = p.anchor if absolute else "."
    parts = p.parts[1:-1] if absolute else p.parts[:-1]
    fd = _walk_beneath(root, parts, make=make, mode=mode, flags=_EXEC_DIR_FLAGS)
    return fd, p.name, os.fstat(fd)


def _verify_parent(path: Path | str, identity: os.stat_result) -> None:
    """Refuse publication if the pathname's parent no longer names the opened directory."""
    parent = Path(path).parent
    current = parent.stat()
    if (current.st_dev, current.st_ino) != (identity.st_dev, identity.st_ino):
        raise OSError(f"parent directory changed during exclusive write: {parent}")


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


def read_regular_file_nofollow(path: Path | str, *, limit: int | None = None) -> bytes | None:
    """Read one current regular file beneath a verified parent, with an optional byte cap.

    A limit of N reads at most N bytes, allowing the caller to identify oversize input. With
    no limit, reads stop at the opened regular file's observed size, not at a growing EOF. The
    no-follow descriptor and inode observations close the check/read gap without following a
    substituted symlink. Disappearance, denial and descriptor failures are unavailable evidence,
    not exceptions that can abort a caller's remaining filesystem work.
    """
    if limit is not None and limit < 0:
        raise ValueError("read limit must be non-negative")
    try:
        dfd, name, identity = _safe_parent(path, make=False)
        try:
            _verify_parent(path, identity)
            fd = os.open(
                name,
                os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0),
                dir_fd=dfd,
            )
            try:
                opened = os.fstat(fd)
                if not stat.S_ISREG(opened.st_mode):
                    return None
                chunks = []
                # Even without a caller cap, stop at the opened regular file's size.
                # This permits growing derived ledgers without an unbounded append-read.
                remaining = opened.st_size if limit is None else limit
                while remaining is None or remaining > 0:
                    maximum = 1 << 20 if remaining is None else min(1 << 20, remaining)
                    chunk = os.read(fd, maximum)
                    if not chunk:
                        break
                    chunks.append(chunk)
                    if remaining is not None:
                        remaining -= len(chunk)
                current = os.stat(name, dir_fd=dfd, follow_symlinks=False)
                if (current.st_dev, current.st_ino) != (opened.st_dev, opened.st_ino):
                    return None
                _verify_parent(path, identity)
                return b"".join(chunks)
            finally:
                os.close(fd)
        finally:
            os.close(dfd)
    except OSError:
        return None


def digest_regular_file_nofollow(path: Path | str, *, upto: int) -> str | None:
    """SHA-256 of the first ``upto`` bytes of one regular file, streamed and nofollow.

    A missing file, substituted path, non-regular descriptor, short prefix or identity
    change returns ``None``. Only the required prefix is read; memory stays one 1 MiB block.
    """
    if upto < 0:
        raise ValueError("digest prefix must be non-negative")
    try:
        dfd, name, identity = _safe_parent(path, make=False)
        try:
            _verify_parent(path, identity)
            fd = os.open(
                name, os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0), dir_fd=dfd
            )
            try:
                opened = os.fstat(fd)
                if not stat.S_ISREG(opened.st_mode):
                    return None
                digest = hasher()
                remaining = upto
                while remaining:
                    chunk = os.read(fd, min(1 << 20, remaining))
                    if not chunk:
                        return None
                    digest.update(chunk)
                    remaining -= len(chunk)
                current = os.stat(name, dir_fd=dfd, follow_symlinks=False)
                if (current.st_dev, current.st_ino) != (opened.st_dev, opened.st_ino):
                    return None
                _verify_parent(path, identity)
                return digest.hexdigest()
            finally:
                os.close(fd)
        finally:
            os.close(dfd)
    except OSError:
        return None


def set_regular_file_mode_nofollow(path: Path | str, mode: int) -> None:
    """Set a regular file's exact mode through its no-follow descriptor before publication."""
    dfd, name, identity = _safe_parent(path, make=False)
    try:
        _verify_parent(path, identity)
        fd = os.open(
            name,
            os.O_WRONLY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0),
            dir_fd=dfd,
        )
        try:
            opened = os.fstat(fd)
            if not stat.S_ISREG(opened.st_mode):
                raise OSError(f"not a regular file: {path}")
            os.fchmod(fd, mode)
            current = os.stat(name, dir_fd=dfd, follow_symlinks=False)
            if (current.st_dev, current.st_ino) != (opened.st_dev, opened.st_ino):
                raise OSError(f"file changed while restoring its mode: {path}")
            _verify_parent(path, identity)
        finally:
            os.close(fd)
    finally:
        os.close(dfd)


def move_path_nofollow(src: Path | str, dst: Path | str) -> None:
    """Rename one entry between verified, no-follow parents without touching external targets."""
    published = False
    src_fd, src_name, src_identity = _safe_parent(src, make=False)
    try:
        dst_fd, dst_name, dst_identity = _safe_parent(dst, make=True, mode=0o700)
        try:
            _verify_parent(src, src_identity)
            _verify_parent(dst, dst_identity)
            os.rename(src_name, dst_name, src_dir_fd=src_fd, dst_dir_fd=dst_fd)
            published = True
            # Close failure cannot undo the rename: suppress it so the caller retains the capture.
        finally:
            if published:
                with contextlib.suppress(OSError):
                    os.close(dst_fd)
            else:
                os.close(dst_fd)
    finally:
        if published:
            with contextlib.suppress(OSError):
                os.close(src_fd)
        else:
            os.close(src_fd)


def scan_capture_entries(root: Path | str, limit: int) -> tuple[list[Path], int]:
    """Explicitly scan at most ``limit + 1`` entries; propagate every enumeration/stat error.

    Directories are traversed without following symlinks; every non-directory is returned,
    including unusual types the caller must retain rather than misclassify as empty.
    """
    entries = []
    seen = 0
    pending = [Path(root)]
    while pending:
        current = pending.pop()
        with os.scandir(current) as listing:
            for entry in listing:
                seen += 1
                if seen > limit:
                    return entries, seen
                kind = entry.stat(follow_symlinks=False).st_mode
                path = Path(entry.path)
                if stat.S_ISDIR(kind):
                    pending.append(path)
                else:
                    entries.append(path)
    return entries, seen


def link_file_exclusive(src: Path | str, dst: Path | str) -> None:
    """Link an existing entry without replacing a peer or following a substituted parent."""
    src_fd, src_name, _ = _safe_parent(src, make=False)
    try:
        dst_fd, dst_name, identity = _safe_parent(dst, make=True)
        try:
            _verify_parent(dst, identity)
            os.link(
                src_name,
                dst_name,
                src_dir_fd=src_fd,
                dst_dir_fd=dst_fd,
                follow_symlinks=False,
            )
            _verify_parent(dst, identity)
        finally:
            os.close(dst_fd)
    finally:
        os.close(src_fd)
    # Unsupported hard links are surfaced: the caller keeps exact recovery, never a copy.


def new_file_mode(path: Path | str, executable: bool) -> int:
    """Native mode for a new file beneath the destination's own ACL/mount defaults."""
    dfd, _, identity = _safe_parent(path, make=True)
    tmp = f".ddflow-mode-{secrets.token_hex(6)}.tmp"
    try:
        _verify_parent(path, identity)
        fd = os.open(
            tmp,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            0o777 if executable else 0o666,
            dir_fd=dfd,
        )
        try:
            return os.fstat(fd).st_mode & 0o777
        finally:
            os.close(fd)
    finally:
        with contextlib.suppress(OSError):
            os.unlink(tmp, dir_fd=dfd)
        os.close(dfd)


def write_file_exclusive(path: Path | str, data: bytes, *, mode: int) -> None:
    """Write and permission a private regular file, then exclusively publish it by hard link.

    No fallback publishes a pathname before permissioning. On linkless filesystems the error
    remains a refusal with recovery, rather than a chmod/unlink race against a peer.
    """
    dfd, name, identity = _safe_parent(path, make=True)
    tmp = f".ddflow-{secrets.token_hex(6)}.tmp"
    try:
        _verify_parent(path, identity)
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=dfd)
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            os.fchmod(stream.fileno(), mode)
        os.link(tmp, name, src_dir_fd=dfd, dst_dir_fd=dfd, follow_symlinks=False)
        _verify_parent(path, identity)
    finally:
        with contextlib.suppress(OSError):
            os.unlink(tmp, dir_fd=dfd)
        os.close(dfd)


def symlink_file_exclusive(path: Path | str, target: bytes) -> None:
    """Create one literal symlink leaf exclusively beneath verified, no-follow parents."""
    dfd, name, identity = _safe_parent(path, make=True)
    try:
        _verify_parent(path, identity)
        os.symlink(target, name, dir_fd=dfd)
        _verify_parent(path, identity)
    finally:
        os.close(dfd)


def is_executable_file(path: Path | str) -> bool:
    """Whether ``path`` is a file this process may execute (`Path.is_file` and `os.access`)."""
    p = Path(path)
    return p.is_file() and os.access(p, os.X_OK)


def _chmod_dir_fd(fd: int, mode: int) -> None:
    """Permission one open capture directory, never the path a peer may have substituted."""
    try:
        os.fchmod(fd, mode)
    except OSError as original:
        # Linux O_PATH descriptors reject fchmod. Their stable proc/devfd name still names
        # the OPEN directory even when the capture pathname has become somebody else's link.
        for root in ("/proc/self/fd", "/dev/fd"):
            try:
                Path(root, str(fd)).chmod(mode)
            except OSError:
                continue
            return
        raise original


#: The isolated child's exit status for an existing path (never searched for in stderr text).
_EXISTS_EXIT = 17


def _mkdir_isolated(path: Path, mode: int) -> tuple[int, int]:
    """Create in a child's own umask and return the fresh directory's device and inode."""
    try:
        made = P.run(
            [
                sys.executable,
                "-c",
                "import os,sys; os.umask(0)\n"
                "try: os.mkdir(sys.argv[1], int(sys.argv[2], 8))\n"
                f"except FileExistsError: sys.exit({_EXISTS_EXIT})\n"
                "st=os.stat(sys.argv[1], follow_symlinks=False); "
                "print(st.st_dev, st.st_ino)",
                str(path),
                format(mode, "o"),
            ],
            check=False,
            capture_output=True,
            text=True,
            timeout=P.TIMEOUTS["probe"],
        )
    except (OSError, P.TimeoutExpired) as exc:
        raise OSError(f"isolated capture directory creation failed ({exc})") from exc
    if made.returncode:
        if made.returncode == _EXISTS_EXIT:  # the child's own signal, not traceback text
            raise FileExistsError(errno.EEXIST, "File exists", str(path))
        raise OSError(f"isolated capture directory creation failed: {made.stderr.strip()}")
    try:
        fields = tuple(int(field) for field in made.stdout.split())
        reported_dev, reported_ino = fields
    except ValueError as exc:
        raise OSError("isolated capture directory creation reported invalid identity") from exc
    return reported_dev, reported_ino


def new_private_dir(path: Path | str, mode: int) -> None:
    """Create one fresh directory of mode without reusing a peer's path.

    Capture metadata is private implementation state, not a restored worktree file: an umask
    that removes owner read must not make crash recovery or temp-tree measurement impossible.
    ``mkdir`` without ``exist_ok`` is the ownership boundary. Permissioning uses a no-follow
    descriptor and verifies its identity, never a pathname chmod through a replacement link.
    Failed setup stays in place: a later pathname removal could delete a peer's replacement.
    """
    path = Path(path)
    if os.name == "nt":
        path.mkdir(mode=mode)
        return
    execute_only = next(
        (flag for name in ("O_PATH", "O_EXEC", "O_SEARCH") if (flag := getattr(os, name, None))),
        None,
    )
    if execute_only is None:
        created_identity = _mkdir_isolated(path, mode)
    else:
        path.mkdir(mode=mode)
    created = path.lstat()
    if not stat.S_ISDIR(created.st_mode):
        raise OSError(f"new capture path is not a directory: {path}")
    if execute_only is None:
        if (created.st_dev, created.st_ino) != created_identity:
            raise OSError(f"new capture directory was replaced during permission setup: {path}")
        if stat.S_IMODE(created.st_mode) != mode:
            raise OSError(f"could not make new capture directory owner-readable: {path}")
        return
    flags = execute_only | os.O_DIRECTORY | os.O_NOFOLLOW
    try:
        fd = os.open(path, flags)
        try:
            opened = os.fstat(fd)
            current = path.lstat()
            if (
                not stat.S_ISDIR(current.st_mode)
                or (current.st_dev, current.st_ino) != (created.st_dev, created.st_ino)
                or (opened.st_dev, opened.st_ino) != (created.st_dev, created.st_ino)
            ):
                raise OSError(f"new capture directory was replaced during permission setup: {path}")
            _chmod_dir_fd(fd, mode)
            opened = os.fstat(fd)
            current = path.lstat()
            if not stat.S_ISDIR(current.st_mode) or (current.st_dev, current.st_ino) != (
                opened.st_dev,
                opened.st_ino,
            ):
                raise OSError(f"new capture directory was replaced during permission setup: {path}")
            if stat.S_IMODE(opened.st_mode) != mode:
                raise OSError(f"could not make new capture directory owner-readable: {path}")
        finally:
            os.close(fd)
    except OSError as exc:
        exc.add_note(f"automatic removal would be unsafe; fresh capture path left at {path}")
        raise


def scan_files(root: Path | str, suffix: str, limit: int) -> dict[str, tuple[int, int]]:
    """`{path relative to root (os.path.relpath form): (mtime_ns, size)}` of the files under
    ``root`` whose name ends in ``suffix``, at most ``limit`` of them (a bound, never a quota).

    One directory walk and one stat per file; a `__pycache__` directory is not entered. What it
    cannot read is skipped, never raised: a file that vanishes mid-walk drops only itself, an
    unreadable directory is skipped whole. The filesystem reads of the stale-code look
    (`surfaces.mcp_codeskew`) live here so that module needs no `os`."""
    root = str(root)
    found: dict[str, tuple[int, int]] = {}
    stack = [root]
    while stack and len(found) < limit:
        try:
            with os.scandir(stack.pop()) as entries:
                for entry in entries:
                    if entry.is_dir(follow_symlinks=False):
                        if entry.name != "__pycache__":
                            stack.append(entry.path)
                    elif entry.name.endswith(suffix) and len(found) < limit:
                        try:
                            st = entry.stat()
                        except OSError:
                            continue  # one file vanishing mid-walk: only it is skipped
                        found[os.path.relpath(entry.path, root)] = (st.st_mtime_ns, st.st_size)
        except OSError:
            continue  # an unreadable directory: skipped whole
    return found
