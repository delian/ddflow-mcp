"""The `Fs` port: copy, move, remove-tree and atomic rename of paths.

`shutil` is imported here and nowhere else once the call sites move in (AU-fs-sweep); the
`fsio-home` import contract only lets the sites that still import it shrink. Atomic text
writes, temporary files and locks stay in `ddflow.infra.fsio` (the `Fsio` port), which calls
this adapter for the path operations: one implementation per function (r-adapters).
"""

from __future__ import annotations

import os
import shutil
import tempfile
from pathlib import Path
from typing import Protocol, runtime_checkable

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


def link_file_exclusive(src: Path | str, dst: Path | str) -> None:
    """Give an existing file entry another name without replacing `dst` or copying its inode.

    `FileExistsError` means a peer already owns `dst`; any unsupported-hard-link error is
    surfaced rather than silently degrading to a metadata-losing copy. `follow_symlinks=False`
    keeps a link entry itself when a caller uses this primitive on one.
    """
    os.link(src, dst, follow_symlinks=False)


def new_git_file_mode(executable: bool) -> int:
    """Permission bits Git gives a newly-created working file under the current umask.

    Observe them from a private probe created as 0777 (executable) or 0666 (regular);
    the OS applies umask atomically at creation. The caller can apply this final mode to
    its own temporary file before exclusive publication, with no post-publication chmod.
    """
    with tempfile.TemporaryDirectory(prefix="ddflow-git-mode-") as directory:
        probe = Path(directory) / "probe"
        fd = os.open(probe, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o777 if executable else 0o666)
        try:
            return os.fstat(fd).st_mode & 0o777
        finally:
            os.close(fd)


def is_executable_file(path: Path | str) -> bool:
    """Whether ``path`` is a file this process may execute (`Path.is_file` and `os.access`)."""
    p = Path(path)
    return p.is_file() and os.access(p, os.X_OK)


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
