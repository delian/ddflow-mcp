"""The durable work directory: ``.ddflow/local/work/<lane-or-item>/`` (RS-durable-work-dir).

A restart wipes /tmp and every session scratchpad; the repository, the git-ignored local layer and
the event log survive. This is the one documented place for what must outlive a command: the lane
brief and rules a lane reads, rollback files of a bulk record change, salvage patches, review and
research outputs. Bounded everywhere: a name is a plain file name (never a path), the folder stays
inside the repository, one directory holds at most ``[work] max_bytes`` (a visible refusal, never a
silent cut), measuring stops at ``[work] scan_max_files`` and a listing at ``[work] list_max``.
Symlinks are never followed; directories are 0700 and files 0600 (a brief can name a secret path).
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath
from typing import Any

from ..adapters import fsio
from ..config import Config

#: A directory name: a plain file name, so it can never be a path or reach outside the work folder.
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}")


@dataclass(frozen=True)
class Size:
    bytes: int = 0
    files: int = 0
    truncated: bool = False  #: measuring stopped at ``scan_max_files``


@dataclass(frozen=True)
class Result:
    ok: bool
    path: Path | None = None
    created: bool = False
    bytes: int = 0
    cap: int = 0
    over: bool = False
    reason: str = ""


def _refuse(reason: str, **kw: Any) -> Result:
    return Result(ok=False, reason=reason, **kw)


def root(repo: Path, cfg: Config) -> tuple[Path | None, str]:
    """(the work folder, reason): the folder ``[work] dir`` names under ``repo``, or why not."""
    raw = str(cfg.work.dir)
    parts = raw.replace("\\", "/").split("/")
    win = PureWindowsPath(raw)
    if not raw.strip() or raw.startswith(("/", "~")) or ".." in parts or win.drive or win.root:
        return None, f"[work] dir {raw!r} must be a path inside the repository"
    return Path(repo) / raw, ""


def measure(path: Path, scan_max: int) -> Size:
    """Bytes and files under ``path`` (symlinks not followed). At most ``scan_max`` ENTRIES of any
    kind (a file, a folder) are looked at, so a tree of folders cannot make the scan unbounded; when
    more exist the answer says so (``truncated``) and counts what was seen."""
    total = files = seen = 0
    cut = False
    try:
        for p in path.rglob("*"):
            if seen >= scan_max:
                cut = True
                break
            seen += 1
            try:
                if p.is_symlink() or not p.is_file():
                    continue
                files += 1
                total += p.stat().st_size
            except OSError:
                continue
    except OSError:
        pass
    return Size(total, files, cut)


def ensure(repo: Path, cfg: Config, name: str) -> Result:
    """Create (if missing) and return ``name``'s work directory; refuse a bad name, a folder
    outside the repository, or a directory already past ``[work] max_bytes``."""
    if not isinstance(name, str) or not _NAME.fullmatch(name):
        return _refuse(
            f"name {name[:40]!r} is not a plain file name (letters, digits, . _ -; at most 80)"
        )
    base, why = root(repo, cfg)
    if base is None:
        return _refuse(why)
    path = base / name
    if path.is_symlink():
        return _refuse(f"{path} is a symlink: a work directory is never followed out of {base}")
    existed = path.is_dir()
    cap = int(cfg.work.max_bytes)
    if not existed:
        try:
            base.mkdir(parents=True, exist_ok=True)
            base.chmod(0o700)
            path.mkdir(mode=0o700)
            path.chmod(0o700)
        except FileExistsError as exc:
            # B-workdir-ensure-mkdir-race: a peer may win mkdir after our is_dir check.
            if path.is_symlink() or not path.is_dir():
                return _refuse(f"cannot create {path}: {exc.strerror or exc}")
            existed = True
        except OSError as exc:
            return _refuse(f"cannot create {path}: {exc.strerror or exc}")
    held = measure(path, int(cfg.work.scan_max_files)).bytes if existed else 0
    if held > cap:
        return _refuse(
            f"{path} holds {held} bytes, past [work] max_bytes {cap}: prune it or raise "
            "the knob",
            path=path, bytes=held, cap=cap, over=True,
        )  # fmt: skip
    return Result(ok=True, path=path, created=not existed, bytes=held, cap=cap)


def _dirs(base: Path) -> list[Path]:
    try:
        found = [p for p in base.iterdir() if p.is_dir() and not p.is_symlink()]
    except OSError:
        return []
    found.sort(key=lambda p: (_mtime(p), p.name), reverse=True)
    return found


def _mtime(p: Path) -> float:
    try:
        return p.stat().st_mtime
    except OSError:
        return 0.0


def listing(repo: Path, cfg: Config) -> list[dict[str, Any]]:
    """The work directories, newest first, at most ``[work] list_max``: name, bytes, files,
    whether measuring was cut, whether it is over its cap, and its modification time."""
    base, _why = root(repo, cfg)
    if base is None or not base.is_dir():
        return []
    cap = int(cfg.work.max_bytes)
    rows = []
    for p in _dirs(base)[: int(cfg.work.list_max)]:
        size = measure(p, int(cfg.work.scan_max_files))
        rows.append(
            {
                "name": p.name,
                "bytes": size.bytes,
                "files": size.files,
                "truncated": size.truncated,
                "over": size.bytes > cap,
                "mtime": _mtime(p),
            }
        )
    return rows


def listing_more(repo: Path, cfg: Config) -> int:
    """How many work directories ``listing`` left out."""
    base, _why = root(repo, cfg)
    if base is None or not base.is_dir():
        return 0
    return max(0, len(_dirs(base)) - int(cfg.work.list_max))


def write_brief(repo: Path, cfg: Config, lane: str, text: str) -> Path | None:
    """Write ``text`` as ``<work>/<lane>/brief.md`` (0600) and return the path; None when the
    name is bad or the write would take the directory past ``[work] max_bytes``."""
    got = ensure(repo, cfg, lane)
    if not got.ok or got.path is None:
        return None
    data = text.encode("utf-8")
    target = got.path / "brief.md"
    if target.is_symlink():  # never write through a link out of the work directory
        return None
    try:
        replaced = target.stat().st_size if target.is_file() else 0
    except OSError:
        replaced = 0
    if got.bytes - replaced + len(data) > got.cap:  # a rewrite replaces the old brief
        return None
    try:
        target.write_bytes(data)
        target.chmod(0o600)
    except OSError:
        return None
    return target


def _under(path: Path, parent: Path) -> bool:
    try:
        return path.is_relative_to(parent)
    except ValueError:
        return False


def tmp_notes(cfg: Config, lanes: Iterable[tuple[str, str]], repo: Path | None = None) -> list[str]:
    """One ``WORK_ONLY_IN_TMP`` line per running lane whose recorded brief path is under the
    temporary directory (a restart wipes it) and not in THIS repository's work folder (``repo``
    given), with the command that makes the durable copy. ``lanes`` is (lane, recorded brief path)."""
    tmp = fsio.system_temp_root()  # the directory a restart wipes, not the project's temp folder
    roots = {tmp, tmp.resolve()}
    work, _why = root(repo, cfg) if repo is not None else (None, "")
    out = []
    for lane, brief in lanes:
        p = Path(brief) if brief else None
        if p is None or not any(_under(p, r) for r in roots):
            continue
        if work is not None and (_under(p, work) or _under(p, work.resolve())):
            continue
        out.append(
            f"WORK_ONLY_IN_TMP: lane {lane}'s brief {brief} is under {tmp}, which a restart "
            f"wipes: keep a durable copy with `ddflow work path {lane}` (then copy it in)"
        )
    return out
