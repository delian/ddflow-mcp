"""The temp scope: which folder is "the temporary directory" of this process (TMP-root).

A command (or an MCP call) runs inside `temp_scope(shared, lane, env)`: ``tempfile`` (through the
three hooks `fsio` binds, this module imports no `tempfile`), `temp_root()` and the environment every
child inherits follow ``lane``; all of it is restored afterwards. Scopes nest, and recompute from the
list of open ones, so two threads that overlap and end in either order leave the process as the
scopes still open want it, and never on the system temp. Nothing is made until a temporary path is
asked for (`prepare_temp`).
"""

from __future__ import annotations

import contextlib
import dataclasses
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path
from typing import Any

from .env import DEFAULT as ENV


@dataclasses.dataclass(frozen=True, eq=False)
class _Scope:
    shared: Path
    lane: Path
    make: Callable[[], None]
    env: Mapping[str, str]


#: The open scopes, innermost last.
_SCOPES: list[_Scope] = []
#: What the process had before the first scope: ``tempdir``, ``system`` (the system temp dir) and
#: ``env`` (the original value, or None, of every variable a scope has set).
_BASE: dict[str, Any] = {}
#: `fsio` binds these: read and write ``tempfile.tempdir``, and ``tempfile.gettempdir``.
_HOOKS: dict[str, Callable[..., Any]] = {}


def bind(get: Callable[[], Any], put: Callable[[Any], None], gettempdir: Callable[[], str]) -> None:
    """Called once by `fsio`, the one home of `tempfile`."""
    _HOOKS.update(get=get, put=put, system=gettempdir)


def _apply() -> None:
    """Make the process match the open scopes: the innermost lane is the temp directory, every open
    scope's variables are set (the inner one wins), the rest is back to what the process had."""
    wanted: dict[str, str] = {}
    for sc in _SCOPES:
        wanted.update(sc.env)
    if _SCOPES:
        _HOOKS["put"](str(_SCOPES[-1].lane))
    elif "tempdir" in _BASE:
        _HOOKS["put"](_BASE["tempdir"])
    for k, v in wanted.items():
        ENV.set(k, v)
    for k, orig in list(_BASE.get("env", {}).items()):
        if k not in wanted:
            ENV.unset(k) if orig is None else ENV.set(k, orig)
    if not _SCOPES:
        _BASE.clear()


@contextlib.contextmanager
def temp_scope(
    shared: Path,
    lane: Path,
    env: Mapping[str, str] | None = None,
    *,
    make: Callable[[], None] | None = None,
) -> Iterator[Path]:
    """Make ``lane`` the temporary directory of this process for the block; ``shared`` is the folder
    all lanes share (`temp_root`), ``env`` the variables every child inherits (``TMPDIR`` among
    them), ``make`` creates the lane folder when a temporary path is first asked for."""
    env = dict(env or {})
    if not _SCOPES:
        _BASE.update(tempdir=_HOOKS["get"](), system=Path(_HOOKS["system"]()), env={})
    for k in env:
        _BASE["env"].setdefault(k, ENV.get(k))
    lane = Path(lane)
    scope = _Scope(
        Path(shared), lane, make or (lambda: lane.mkdir(parents=True, exist_ok=True)), env
    )
    _SCOPES.append(scope)
    _apply()
    try:
        yield lane
    finally:
        _SCOPES.remove(scope)
        _apply()


def prepare_temp() -> None:
    """Make the open scope's lane folder if it is not there yet (nothing without a scope)."""
    if _SCOPES and not _SCOPES[-1].lane.is_dir():
        _SCOPES[-1].make()


def temp_root() -> Path:
    """The folder a fixed-name file shared between processes belongs in: the project's shared temp
    root inside a scope (every lane of the project sees it), else the system temp."""
    return _SCOPES[-1].shared if _SCOPES else Path(_HOOKS["system"]())


def system_temp_root() -> Path:
    """The system temporary directory, whatever scope is open: the place a restart wipes."""
    return _BASE["system"] if _SCOPES else Path(_HOOKS["system"]())


def scope_originals() -> dict[str, str | None]:
    """The value (None: unset) every variable a scope has set had before the first scope."""
    return dict(_BASE.get("env", {})) if _SCOPES else {}
