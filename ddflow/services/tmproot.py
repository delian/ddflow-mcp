"""The project-local temp root (TMP-root, D-project-local-tmp-2026-11-23).

Everything ddflow makes in a temporary place lives under ONE folder of the project, ``<project>/
.ddflow/local/tmp`` (``[tmp].root``), one ``<lane>/`` subfolder per lane, mode 0700, git-ignored:
ci scratch trees and their venvs, gate scratch space, lane launch homes, pytest's base temp. The
system temp directory is used only when the operator opts in (``[tmp].allow_system``, or an explicit
``[tmp].root`` outside the project): ddflow never picks `/tmp` itself.

* `shared_root` / `lane_dir` resolve the folders (pure; ``create=True`` makes them).
* `active` is the scope a command runs in: `tempfile`, `fsio` and the environment every child
  inherits (``TMPDIR``, pytest's ``PYTEST_DEBUG_TEMPROOT``) point at the lane folder. It makes
  nothing until something asks for a temporary path.
* `env_for` is the environment of a child started for ANOTHER lane (a lane launch): that lane's own
  folder, never the launcher's.
* `socket_dir` is a short per-lane folder for Unix sockets (a path is at most 107 bytes); it fails
  closed, naming the length, rather than hand back a path `bind` would refuse. (The pty adapter,
  `adapters.pty`, can also reach a longer path through a directory descriptor on Linux; a socket user
  without that, and a portable one, takes this folder.)
* `ensure_room` / `report` bound a lane's folder by ``[tmp].max_bytes``.
"""

from __future__ import annotations

import contextlib
import re
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..adapters import fsio
from ..adapters.digest import content_digest
from ..config import Config

#: The AF_UNIX `sun_path` limit on Linux, bytes (108 with the NUL).
SOCKET_PATH_MAX = 107
#: Bytes a socket file name may need below the socket dir (``ddflow-<12 hex>.sock`` and slack).
SOCKET_NAME_ROOM = 20
#: Longest lane folder name; a longer lane name is cut and given a short hash.
LANE_NAME_MAX = 48
#: Most files `usage` counts before it says "at least".
SCAN_MAX_FILES = 200_000
#: Largest subfolders a refusal names.
TOP_NAMED = 3
_LANE_OK = re.compile(r"[^A-Za-z0-9._-]+")


#: (lane folder, cap) of the open `active` scopes, innermost last: what `ensure_room_active` checks.
_OPEN: list[tuple[Path, int]] = []


class TmpError(Exception):
    """A temp root that cannot be used (too deep for a socket, over its size cap)."""


def lane_name(lane: str) -> str:
    """A folder name for ``lane``: plain characters, never a path, at most `LANE_NAME_MAX`."""
    name = _LANE_OK.sub("-", (lane or "").strip()).strip(".-")
    if not name:
        return "lane"
    if len(name) > LANE_NAME_MAX:
        digest = content_digest(lane, length=8)
        name = f"{name[: LANE_NAME_MAX - 9]}-{digest}"
    return name


def _project(repo: Path) -> Path:
    return Path(repo)


def shared_root(repo: Path, cfg: Config) -> Path:
    """The folder all lanes' temporary folders are in. ``[tmp].root`` when set (relative to the
    project), else the project's ``.ddflow/local/tmp``, else (``allow_system``) the system temp."""
    root = (cfg.tmp.root or "").strip()
    if root:
        p = Path(root).expanduser()
        return p if p.is_absolute() else _project(repo) / p
    if cfg.tmp.allow_system:
        return fsio.system_temp_root()
    return _project(repo) / ".ddflow" / "local" / "tmp"


def is_system(repo: Path, cfg: Config) -> bool:
    """True when the root is the system temp (the explicit opt-in)."""
    return not (cfg.tmp.root or "").strip() and bool(cfg.tmp.allow_system)


def lane_dir(repo: Path, cfg: Config, lane: str, *, create: bool = False) -> Path:
    """``<root>/<lane>``; created private (0700) when asked."""
    d = shared_root(repo, cfg) / lane_name(lane)
    if create:
        make_private(d)
    return d


def make_private(d: Path) -> None:
    """``d`` and its parents up to the shared root: directories with mode 0700, the topmost with a
    ``.gitignore`` of ``*`` of its own (so an explicit root inside the project is never committed)."""
    parent = d.parent
    fresh = not parent.exists()
    fsio.ensure_ignored_dir(parent, comment="ddflow temporary data: never committed")
    if (
        fresh
    ):  # a folder that was already there (an explicit root like /srv/tmp) is not ours to chmod
        with contextlib.suppress(OSError):
            parent.chmod(0o700)
    d.mkdir(mode=0o700, exist_ok=True)
    with contextlib.suppress(OSError):
        d.chmod(0o700)


def env_for(repo: Path, cfg: Config, lane: str, *, create: bool = False) -> dict[str, str]:
    """The environment a child started for ``lane`` gets: its OWN lane folder as ``TMPDIR`` and
    ``PYTEST_DEBUG_TEMPROOT`` (not the launcher's), and with ``[tmp].cache_in_project`` the package
    caches inside the project. Empty for the system opt-in."""
    if is_system(repo, cfg):
        return {}
    lane_path = lane_dir(repo, cfg, lane, create=create)
    env = {"TMPDIR": str(lane_path), "PYTEST_DEBUG_TEMPROOT": str(lane_path)}
    if cfg.tmp.cache_in_project:
        cache = shared_root(repo, cfg) / "cache"
        env["UV_CACHE_DIR"] = str(cache / "uv")
        env["XDG_CACHE_HOME"] = str(cache / "xdg")
    return env


def lane_env(repo: Path, cfg: Config, lane: str) -> dict[str, str]:
    """`env_for` for a lane about to LAUNCH: refused (`TmpError`) when its folder is over the cap,
    otherwise made, so the child finds it."""
    ensure_room(repo, cfg, lane)
    return env_for(repo, cfg, lane, create=True)


@contextlib.contextmanager
def active(repo: Path, cfg: Config, lane: str) -> Iterator[Path]:
    """Run a block with the lane's temp folder as the process's temp directory (``tempfile``,
    `fsio`, and the environment of every child). Nothing is created until a temporary path is
    asked for. The system opt-in changes nothing."""
    path = lane_dir(repo, cfg, lane)
    if is_system(repo, cfg):
        yield path
        return
    shared = shared_root(repo, cfg)
    try:  # made now, not at first use: the folder is exported to every child (PYTEST_DEBUG_TEMPROOT
        make_private(path)  # is a root pytest makes `pytest-of-<user>` in WITHOUT parents)
    except OSError as e:
        raise TmpError(
            f"cannot make the temp folder {path}: {e.strerror or e}; set [tmp].root to a "
            "folder that can be made (`ddflow config tmp.root <folder>`) or [tmp].allow_system"
        ) from e
    _OPEN.append((path, int(cfg.tmp.max_bytes)))
    try:
        with fsio.temp_scope(
            shared, path, env_for(repo, cfg, lane), make=lambda: make_private(path)
        ):
            yield path
    finally:
        _OPEN.pop()


def socket_dir(repo: Path, cfg: Config, lane: str, *, create: bool = False) -> Path:
    """A SHORT per-lane folder for Unix sockets: ``<root>/s/<hash of the lane>``. The path plus a
    socket name must fit the AF_UNIX limit (`SOCKET_PATH_MAX` bytes); a deep project path does not,
    and then this raises with the length instead of returning a path `bind` would refuse."""
    short = content_digest(lane, length=8)
    d = shared_root(repo, cfg) / "s" / short
    need = len(str(d).encode()) + 1 + SOCKET_NAME_ROOM
    if need > SOCKET_PATH_MAX:
        raise TmpError(
            f"the socket folder {d} would need {need} bytes for a socket path, past the "
            f"{SOCKET_PATH_MAX} a Unix socket allows: set a shorter [tmp].root "
            "(`ddflow config tmp.root /short/path`)"
        )
    if create:
        make_private(d.parent)
        d.mkdir(mode=0o700, exist_ok=True)
        with contextlib.suppress(OSError):
            d.chmod(0o700)
    return d


@dataclass(frozen=True)
class Usage:
    bytes: int = 0
    files: int = 0
    truncated: bool = False
    top: tuple[tuple[str, int], ...] = ()  #: (subfolder, bytes), largest first


def usage(path: Path, *, max_files: int = SCAN_MAX_FILES) -> Usage:
    """Bytes under ``path`` (symlinks not followed, at most ``max_files`` files counted) and its
    largest immediate subfolders."""
    base = Path(path)
    if not base.is_dir():
        return Usage()
    total = files = 0
    per: dict[str, int] = {}
    truncated = False
    try:
        children = sorted(base.iterdir())
    except OSError:
        return Usage()
    for child in children:
        try:
            walk = [child] if not child.is_dir() or child.is_symlink() else child.rglob("*")
            for p in walk:
                if files >= max_files:
                    truncated = True
                    break
                if p.is_symlink() or not p.is_file():
                    continue
                files += 1
                size = p.lstat().st_size
                total += size
                per[child.name] = per.get(child.name, 0) + size
        except OSError:
            continue
        if truncated:
            break
    top = tuple(sorted(per.items(), key=lambda kv: (-kv[1], kv[0]))[:TOP_NAMED])
    return Usage(total, files, truncated, top)


def ensure_room(repo: Path, cfg: Config, lane: str) -> None:
    """Refuse (`TmpError`) when the lane's temp folder is already past ``[tmp].max_bytes``, naming
    the largest subfolders. The system opt-in is not ours to measure."""
    if is_system(repo, cfg):
        return
    _check(lane_dir(repo, cfg, lane), lane, int(cfg.tmp.max_bytes))


def _check(path: Path, lane: str, cap: int) -> None:
    got = usage(path)
    if got.truncated or got.bytes > cap:
        named = ", ".join(f"{n} ({b} bytes)" for n, b in got.top)
        held = (
            f"holds more than {got.files} files ({got.bytes}+ bytes counted, the scan stops there)"
            if got.truncated
            else f"holds {got.bytes} bytes"
        )
        raise TmpError(
            f"the temp folder of lane {lane} {held}, past [tmp].max_bytes {cap}: largest "
            f"{named or 'files'} (`ddflow work tmp` reports it; remove them or raise the cap)"
        )


def ensure_room_active() -> None:
    """`ensure_room` for the lane of the open `active` scope (no scope: nothing to bound). What a
    ci scratch tree asks before it makes one, with no config of its own at hand."""
    if _OPEN:
        path, cap = _OPEN[-1]
        _check(path, path.name, cap)


def report(repo: Path, cfg: Config, lane: str) -> dict[str, Any]:
    """What `ddflow work tmp` says: the root, the lane folder, its size against the cap."""
    lane_path = lane_dir(repo, cfg, lane)
    got = usage(lane_path)
    cap = int(cfg.tmp.max_bytes)
    return {
        "root": str(shared_root(repo, cfg)),
        "lane_dir": str(lane_path),
        "bytes": got.bytes,
        "files": got.files,
        "truncated": got.truncated,
        "cap": cap,
        "over": got.truncated or got.bytes > cap,
        "top": [{"name": n, "bytes": b} for n, b in got.top],
        "system": is_system(repo, cfg),
    }
