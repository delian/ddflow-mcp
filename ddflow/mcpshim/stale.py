"""Has the source a worker started on changed since (B183a60f80a)?

A stdio server imports ddflow once and never looks again, so after the checkout changed it
served old code (`ddflow_claim`: `Lease.__init__() got an unexpected keyword argument
'session'`). The shim therefore remembers what the package's python files looked like just
BEFORE it started a worker (`scan`: relative path -> (mtime_ns, size), bounded) and compares
it with the files now (`changed`); the shim swaps the worker when they differ.

Ports and adapters: none. This is the stdlib-only shim package (the shim imports this module and
must stay small), so its filesystem, pid and PATH reads are direct, as `wire`, `clientstore` and
`child` already do; the doctor service reaches them only through this module.
Stdlib only (the shim imports this module); a scan never raises: what it cannot stat is skipped.
`stamp` is a short digest of a scan, for logs, swap results and the registry doctor reads.
"""

from __future__ import annotations

import json
import os
import sys
import zlib
from pathlib import Path

#: At most this many python files are looked at (the package has ~1.5k): a bound, never a quota.
MAX_FILES = 5000
#: Changed files named in a message; the rest is a count.
SHOWN = 4

Scan = dict[str, tuple[int, int]]


def package_root() -> Path:
    """The `ddflow` package directory this process imports its code from."""
    return Path(__file__).resolve().parent.parent


def scan(root: Path | str, limit: int = MAX_FILES) -> Scan:
    """`{path relative to root: (mtime_ns, size)}` of the python files under `root` (never
    `__pycache__`), at most `limit` of them. One walk and one stat per file."""
    found: Scan = {}
    stack = [str(root)]
    while stack and len(found) < limit:
        top = stack.pop()
        try:
            with os.scandir(top) as entries:
                for entry in entries:
                    if entry.is_dir(follow_symlinks=False):
                        if entry.name != "__pycache__":
                            stack.append(entry.path)
                    elif entry.name.endswith(".py") and len(found) < limit:
                        try:
                            st = entry.stat()
                        except OSError:
                            continue
                        found[os.path.relpath(entry.path, str(root))] = (st.st_mtime_ns, st.st_size)
        except OSError:
            continue
    return found


def changed(before: Scan, now: Scan) -> list[str]:
    """The files added, removed or modified between two scans, sorted."""
    return sorted(k for k in before.keys() | now.keys() if before.get(k) != now.get(k))


def stamp(files: Scan) -> str:
    """A 12-hex digest of a scan (change detection, not security): equal for equal source."""
    text = "\n".join(f"{n}\0{m}\0{z}" for n, (m, z) in sorted(files.items()))
    return f"{zlib.crc32(text.encode('utf-8', 'replace')):08x}{len(files) & 0xFFFF:04x}"


def describe(files: list[str]) -> str:
    named = ", ".join(files[:SHOWN])
    more = f", +{len(files) - SHOWN} more" if len(files) > SHOWN else ""
    return f"{len(files)} python file(s) changed ({named}{more})"


#: Where each running shim says what source its worker started on (git-ignored, derived).
REGISTRY = Path(".ddflow") / "local" / "mcp-servers"
#: Most sibling records a write looks at (dead ones are dropped): a bound, never a quota.
MAX_RECORDS = 64


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True  # exists, another user's
    return True


def record(repo: Path | str, src_root: Path | str, files: Scan, swap: bool) -> None:
    """Say, for `ddflow doctor`, which source this shim's current worker started on. Never
    raises (a courtesy), writes atomically, and drops the records of shims that are gone."""
    where = Path(repo) / REGISTRY
    try:
        where.mkdir(parents=True, exist_ok=True)
        for old in sorted(where.glob("*.json"))[:MAX_RECORDS]:
            if old.stem.isdigit() and not _alive(int(old.stem)):
                old.unlink(missing_ok=True)
        data = {"pid": os.getpid(), "src_root": str(src_root), "stamp": stamp(files), "swap": swap}
        tmp = where / f".{os.getpid()}.tmp"
        with tmp.open("w", encoding="utf-8") as out:
            out.write(json.dumps(data))
        tmp.replace(where / f"{os.getpid()}.json")
    except OSError:
        pass


def forget(repo: Path | str) -> None:
    try:
        (Path(repo) / REGISTRY / f"{os.getpid()}.json").unlink(missing_ok=True)
    except OSError:
        pass


def records(repo: Path | str) -> list[dict]:
    """The records of the shims still running (a dead pid, or a malformed file, is skipped)."""
    out: list[dict] = []
    for path in sorted((Path(repo) / REGISTRY).glob("*.json"))[:MAX_RECORDS]:
        try:
            data = json.loads(path.read_text("utf-8"))
        except (OSError, ValueError):
            continue
        ok = isinstance(data, dict) and isinstance(data.get("pid"), int)
        if ok and isinstance(data.get("stamp"), str) and isinstance(data.get("src_root"), str):
            if _alive(data["pid"]):
                out.append(data)
    return out


def script_installed(name: str = "ddflow-mcp") -> bool:
    """Is the entry script beside this interpreter or on PATH (an install older than the
    entry point has neither)?"""
    dirs = [str(Path(sys.executable).parent), *os.environ.get("PATH", "").split(os.pathsep)]
    return any(d and os.access(os.path.join(d, name), os.X_OK) for d in dirs)


def record_worker(shim, worker) -> None:
    """Register `worker` as the one `shim` now serves with (called once it IS current)."""
    record(shim.repo, shim.src_root, worker.src, bool(shim.lim["stale_swap"]))
