"""Bounded structured encoders and no-follow regular-file reads.

The parent-directory helpers stay in :mod:`ddflow.adapters.fs`; local imports avoid a
cycle when either module is imported first. Public callers continue importing these
functions from ``ddflow.adapters.fs`` or ``ddflow.infra.fsio``.
"""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path
from typing import Any

from .digest import hasher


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
    from .fs import _safe_parent, _verify_parent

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


def digest_regular_file_nofollow(path: Path | str, *, upto: int) -> str | None:
    """SHA-256 of the first ``upto`` bytes of one regular file, streamed and nofollow.

    A missing file, substituted path, non-regular descriptor, short prefix or identity
    change returns ``None``. Only the required prefix is read; memory stays one 1 MiB block.
    """
    from .fs import _safe_parent, _verify_parent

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
                digest_value = _digest_open_fd(fd, upto)
                current = os.stat(name, dir_fd=dfd, follow_symlinks=False)
                if (current.st_dev, current.st_ino) != (opened.st_dev, opened.st_ino):
                    return None
                _verify_parent(path, identity)
                return digest_value
            finally:
                os.close(fd)
        finally:
            os.close(dfd)
    except OSError:
        return None


def regular_file_token_nofollow(
    path: Path | str, *, upto: int | None = None
) -> tuple[int | str, ...] | None:
    """Return regular-file identity, with bounded exact hashing when requested.

    Small complete files include a digest. Larger valid shards never force an
    unbounded hash/read under the append lock: proof preparation and cold rebuild
    use metadata and validate their bounded hash-chains outside that lock instead.
    """
    from .fs import _safe_parent, _verify_parent

    if upto is not None and (type(upto) is not int or upto < 0):
        return None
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
                current = os.stat(name, dir_fd=dfd, follow_symlinks=False)
                _verify_parent(path, identity)
                if (current.st_dev, current.st_ino) != (opened.st_dev, opened.st_ino):
                    return None
                if upto is not None and opened.st_size <= upto:
                    digest = _digest_open_fd(fd, opened.st_size)
                    if digest is None:
                        return None
                    return (opened.st_dev, opened.st_ino, opened.st_mode, opened.st_size, digest)
                return (
                    opened.st_dev,
                    opened.st_ino,
                    opened.st_mode,
                    opened.st_size,
                    opened.st_mtime_ns,
                    opened.st_ctime_ns,
                )
            finally:
                os.close(fd)
        finally:
            os.close(dfd)
    except OSError:
        return None
