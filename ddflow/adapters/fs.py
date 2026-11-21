"""The `Fs` port: copy, move, remove-tree and atomic rename of paths.

`shutil` is imported here and nowhere else once the call sites move in (AU-fs-sweep); the
`fsio-home` import contract only lets the sites that still import it shrink. Atomic text
writes, temporary files and locks stay in `ddflow.infra.fsio` (the `Fsio` port), which calls
this adapter for the path operations: one implementation per function (r-adapters).
"""

from __future__ import annotations

import os
import shutil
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
        os.replace(src, dst)


#: The shared default instance.
DEFAULT: Fs = LocalFs()


def which(cmd: str) -> str | None:
    """The first executable named ``cmd`` on ``PATH`` (``shutil.which``), or ``None``.

    ``shutil.which`` is a ``shutil`` function, so it lives here -- the ``fsio-home``
    import contract keeps ``shutil`` in this one module -- and callers reach it through
    this adapter rather than importing ``shutil`` directly.
    """
    return shutil.which(cmd)


def is_executable_file(path: Path | str) -> bool:
    """Whether ``path`` is a file this process may execute (`Path.is_file` and `os.access`)."""
    p = Path(path)
    return p.is_file() and os.access(p, os.X_OK)
