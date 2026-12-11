"""Bounded structured encoders and descriptor-safe file-read facades.

Native descriptor operations live in :mod:`ddflow.adapters.fsio_beneath`. Parent
verification is supplied by :mod:`ddflow.adapters.fs` at call time, preserving dependency
direction. Public callers continue importing these names from ``adapters.fs`` or
``infra.fsio``.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from . import fs as _fs
from .fsio_beneath import (
    _digest_open_fd as _digest_fd_port,
)
from .fsio_beneath import (
    digest_regular_file_nofollow as _digest_file,
)
from .fsio_beneath import (
    encode_json_bounded as _bounded_json,
)
from .fsio_beneath import (
    read_regular_file_nofollow as _read_file,
)
from .fsio_beneath import (
    regular_file_token_nofollow as _file_token,
)


def _parents():
    """Resolve current parent-verification functions without a module import cycle."""
    return _fs._safe_parent, _fs._verify_parent


def encode_json_bounded(value: Any, *, limit: int, sort_keys: bool = False) -> str | None:
    return _bounded_json(value, limit=limit, sort_keys=sort_keys)


def read_regular_file_nofollow(path: Path | str, *, limit: int | None = None) -> bytes | None:
    return _read_file(path, _parents(), limit=limit)


def _digest_open_fd(fd: int, upto: int) -> str | None:
    return _digest_fd_port(fd, upto)


def digest_regular_file_nofollow(path: Path | str, *, upto: int) -> str | None:
    return _digest_file(path, _parents(), upto=upto)


def regular_file_token_nofollow(
    path: Path | str, *, upto: int | None = None
) -> tuple[int | str, ...] | None:
    return _file_token(path, _parents(), upto=upto)
