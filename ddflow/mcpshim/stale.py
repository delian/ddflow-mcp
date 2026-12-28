"""Has the source a worker started on changed since (B183a60f80a), and has the shim's own?

A stdio server imports ddflow once and never looks again, so after the checkout changed it
served old code (`ddflow_claim`: `Lease.__init__() got an unexpected keyword argument
'session'`). The shim therefore remembers what the package's python files held just BEFORE it
started a worker (`Source`) and asks it what changed (`Source.changed`); the shim swaps the
worker when anything did. A swap does not replace the shim itself, so its own files
(`own_scan`) are compared apart, with what they were when the shim started (B0215ea656a).

A change is a change of CONTENT: a rewrite that keeps size and mtime counts (its ctime moved),
a touch or a new hard link does not. A look costs one stat per known file and directory;
directories are listed only when one of them was written, files read only when their stat moved.
What was written in the last seconds (`SETTLE_NS`) is listed and read at every look until it settles.
Windows has no such ctime: there a rewrite that keeps size and mtime is not seen.

Ports and adapters: none. This is the stdlib-only shim package (the shim imports this module and
must stay small), so its filesystem, pid and PATH reads are direct, as `wire`, `clientstore` and
`child` already do; the doctor service reaches them only through this module.
Stdlib only (the shim imports this module, and before its baseline is taken: it imports no other
shim module than `wire`, `mcpshim/__init__.py`); a scan never raises: what it cannot stat is skipped.
`stamp` is a short digest of a scan, for logs, swap results and the registry doctor reads.
"""

from __future__ import annotations

import contextlib
import json
import os
import threading
import time
import zlib
from pathlib import Path

from .wire import log

#: The kept tool list of a shim's client: `<pid>.tools` beside its record, and the most it may hold.
HELD = ".tools"
MAX_HELD_BYTES = 2_000_000
#: At most this many python files are looked at (the package has ~1.9k): a bound, never a quota.
MAX_FILES = 5000
#: Changed files named in a message; the rest is a count.
SHOWN = 4
#: What was written this recently is looked at again, a directory by listing it and a file by
#: reading it: within one tick of the filesystem's clock (up to 2 s on some) a second write leaves
#: the times alone.
SETTLE_NS = 2_000_000_000
#: The shim's own code below the package root: this directory and this file, nothing else.
OWN_DIR, OWN_FILE = "mcpshim", "__init__.py"

_RECORDING = threading.Lock()

Scan = dict[str, tuple[int, int]]  # path below the root, `/` between -> (size, crc32)
_Seen = tuple[int, int, int]  # (mtime_ns, size, ctime_ns)


def package_root() -> Path:
    """The `ddflow` package directory this process imports its code from."""
    return Path(__file__).resolve().parent.parent


def _seen(path: Path) -> _Seen | None:
    try:
        st = path.stat()
    except OSError:
        return None
    return st.st_mtime_ns, st.st_size, st.st_ctime_ns


def _trusted(sig: _Seen) -> _Seen | None:
    """`sig` as something to compare with later, or None: too young to show the next write."""
    return sig if max(sig[0], sig[2]) < time.time_ns() - SETTLE_NS else None


def _content(path: Path) -> tuple[int, int]:
    try:
        data = path.read_bytes()
    except OSError:
        return -1, 0  # there, but unreadable
    return len(data), zlib.crc32(data)


class Source:
    """The python files under `root` (never `__pycache__`), at most `limit` of them, as they
    were when this was made. A file is stat'ed before it is read, so a write in between shows as
    a change of its stat, never as an unseen one."""

    def __init__(self, root: Path | str, limit: int = MAX_FILES):
        self.root, self.limit = Path(root), limit
        self.dirs: dict[Path, int] = {}  # directory -> mtime_ns (-1: list it again)
        self.paths = self._list()  # the latest listing: path relative to the root -> where it is
        sigs = ((rel, _seen(path)) for rel, path in self.paths.items())
        self.seen = {rel: _trusted(sig) for rel, sig in sigs if sig is not None}
        self.files: Scan = {rel: _content(self.paths[rel]) for rel in self.seen}

    def _list(self) -> dict[str, Path]:
        """The files there now; remembers the directories they were listed from."""
        found: dict[str, Path] = {}
        self.dirs = {}
        stack = [("", self.root)]
        settled = time.time_ns() - SETTLE_NS
        while stack and len(found) < self.limit:
            rel, top = stack.pop()
            try:
                mtime = top.stat().st_mtime_ns  # before the listing: a later write shows
                self.dirs[top] = mtime if mtime < settled else -1
                with os.scandir(top) as entries:
                    for entry in entries:
                        if entry.is_dir(follow_symlinks=False):
                            if entry.name != "__pycache__":
                                stack.append((f"{rel}{entry.name}/", top / entry.name))
                        elif entry.name.endswith(".py") and len(found) < self.limit:
                            found[rel + entry.name] = top / entry.name
            except OSError:
                continue
        return found

    def _dirs_moved(self) -> bool:
        for top, before in self.dirs.items():
            try:
                if top.stat().st_mtime_ns != before:
                    return True
            except OSError:
                return True
        return not self.dirs

    def changed(self) -> list[str]:
        """The files added, removed or rewritten since, sorted."""
        if self._dirs_moved():
            self.paths = self._list()  # kept: the next look may list nothing
        out = [rel for rel in self.files if rel not in self.paths]
        for rel, path in self.paths.items():
            sig = _seen(path)
            if rel not in self.files:
                if sig is not None:  # (else it is gone again)
                    out.append(rel)
            elif sig is None:
                out.append(rel)
            elif sig != self.seen[rel]:
                if _content(path) != self.files[rel]:
                    out.append(rel)
                else:
                    self.seen[rel] = _trusted(sig)  # touched, relinked: not read again
        return sorted(out)


def scan(root: Path | str, limit: int = MAX_FILES) -> Scan:
    """What the python files under `root` hold now."""
    return Source(root, limit).files


def own_scan(root: Path | str) -> Scan:
    """What the shim's own code under the package `root` holds now. A worker swap does not
    replace it: the shim process keeps what it imported."""
    found = {f"{OWN_DIR}/{k}": v for k, v in scan(Path(root) / OWN_DIR).items()}
    first = Path(root) / OWN_FILE
    if _seen(first) is not None:
        found[OWN_FILE] = _content(first)
    return found


def own_settled(root: Path | str) -> bool:
    """Whether the shim's own code has been left alone for `SETTLE_NS`. A merge writes many files
    in a row: a shim that starts in between would import half of it. The directories count too: a
    removed file shows nowhere else."""
    top = Path(root)
    sigs = [_seen(top / rel) for rel in ("", OWN_DIR, *own_scan(root))]
    newest = max((sig[2] for sig in sigs if sig is not None), default=0)
    return not 0 <= time.time_ns() - newest < SETTLE_NS  # (a time in the future is no news)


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
#: In the same directory: which shim code `ddflow upgrade` asked the running shims to restart on,
#: one stamp per line. A stamp and no pid: a shim compares it with what is on disk, so code that
#: came after the command is not covered, and asking twice is asking once.
ASKED = "restart-asked"
#: Most sibling records a write looks at (dead ones are dropped): a bound, never a quota.
MAX_RECORDS = 64


def _pid_of(name: str, kind: str = ".json") -> int:
    """The process a record file is named after, 0 when it is named after none. Only the name
    `record` gives it counts, so a process has one file."""
    stem = name.removesuffix(kind)
    pid = int(stem) if stem.isascii() and stem.isdecimal() else 0
    return pid if name == f"{pid}{kind}" else 0


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except (ProcessLookupError, OverflowError):  # (a number no process can have)
        return False
    except OSError:
        return True  # exists, another user's
    return True


def _put(where: Path, name: str, text: str) -> None:
    """Write a file of the registry whole or not at all: others read it at any moment."""
    tmp = where / f".{name}.{os.getpid()}.tmp"
    with tmp.open("w", encoding="utf-8") as out:
        out.write(text)
    tmp.replace(where / name)


def record(
    repo: Path | str,
    src_root: Path | str,
    files: Scan,
    swap: bool,
    own: Scan,
    refused: str = "",
    restart: int = 0,
    connection: str = "",
) -> None:
    """Say, for `ddflow doctor`, which source this shim's current worker started on and which
    code the shim itself (`own`) runs. Never raises (a courtesy), writes atomically, and drops
    the records of shims that are gone."""
    where = Path(repo) / REGISTRY
    try:
        where.mkdir(parents=True, exist_ok=True)
        for kind in (".json", HELD):
            for old in sorted(where.glob(f"*{kind}"))[:MAX_RECORDS]:
                if (pid := _pid_of(old.name, kind)) and not _alive(pid):
                    old.unlink(missing_ok=True)
        data = {
            "pid": os.getpid(),
            "src_root": str(src_root),
            "stamp": stamp(files),
            "swap": swap,
            "shim": stamp(own),
            "refused": refused,  # why the shim could not restart itself ("": it did not try)
            "connection": connection,  # the client's: `held` finds the list it was given by it
            "restart": restart,  # whether it may: `limits.RESTART_*` (0: off)
        }
        _put(where, f"{os.getpid()}.json", json.dumps(data))
    except OSError:
        pass


def ask(repo: Path | str, stamps: set[str]) -> None:
    """Ask every shim that was told to wait for it ([mcp].shim_hard_restart = on_upgrade) to
    restart on the code with one of these `stamps`. Replaces what was asked before. OSError when
    it cannot be written."""
    where = Path(repo) / REGISTRY
    where.mkdir(parents=True, exist_ok=True)
    _put(where, ASKED, "\n".join(sorted(stamps)[:MAX_RECORDS]))


def asked(repo: Path | str, own: str) -> bool:
    """Whether `ddflow upgrade` asked for a restart on the shim code with the stamp `own`."""
    try:
        with (Path(repo) / REGISTRY / ASKED).open("rb") as f:
            return own.encode() in f.read(MAX_RECORDS * 16).splitlines()
    except OSError:
        return False


def forget(repo: Path | str, *, tools: bool = True) -> None:
    """Drop this process's record, and the tool list of its client unless `tools` is false (the
    shim restarted in place: the client still holds that list)."""
    try:
        (Path(repo) / REGISTRY / f"{os.getpid()}.json").unlink(missing_ok=True)
    except OSError:
        pass
    if tools:
        hold(repo, None)


def hold(repo: Path | str, data: dict | None) -> None:
    """Keep the tool list this shim's client was given (`mcpshim.held`); None: it has none. Never
    raises. What cannot be kept, or is too big, leaves no older list behind."""
    where = Path(repo) / REGISTRY
    name = f"{os.getpid()}{HELD}"
    try:
        text = json.dumps(data, separators=(",", ":")) if data is not None else ""
        if text and len(text) <= MAX_HELD_BYTES:
            where.mkdir(parents=True, exist_ok=True)
            _put(where, name, text)
        else:
            (where / name).unlink(missing_ok=True)
    except (OSError, ValueError, TypeError, RecursionError):
        with contextlib.suppress(OSError):
            (where / name).unlink(missing_ok=True)


def held(repo: Path | str, rec: dict) -> dict | None:
    """The tool list the client of the server with the record `rec` was last given; None when it
    is not known: none was kept, it cannot be read, or it is another connection's."""
    try:
        path = Path(repo) / REGISTRY / f"{rec['pid']}{HELD}"
        if path.stat().st_size > MAX_HELD_BYTES * 4:  # (characters, as `hold` counts, to bytes)
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return None
    ok = (
        isinstance(data, dict)
        and bool(rec.get("connection"))
        and data.get("connection") == rec["connection"]
        and all(isinstance(data.get(k), bool) for k in ("modern", "announce", "listening"))
        and isinstance(data.get("protocol"), str)
        and all(_texts(data.get(k)) for k in ("client", "env"))
        and isinstance(data.get("tools"), list)
        and all(
            isinstance(t, dict)
            and isinstance(t.get("name"), str)
            and isinstance(t.get("inputSchema"), dict)
            for t in data["tools"]
        )
    )
    return data if ok else None


def own_held(repo: Path | str, connection: str) -> dict | None:
    """`held` of this process, which serves `connection`."""
    return held(repo, {"pid": os.getpid(), "connection": connection})


def _texts(value: object) -> bool:
    return isinstance(value, dict) and all(isinstance(v, str) for v in value.values())


def _read(path: Path, pid: int) -> dict | None:
    """The record of `pid` in `path`, or None when it is not one."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise
    except (OSError, ValueError, RecursionError):
        return None
    if not isinstance(data, dict) or type(data.get("pid")) is not int or data["pid"] != pid:
        return None
    # `shim` and `refused` came later: a record without them is an older shim's, not a damaged one
    late = all(isinstance(data.get(k, ""), str) for k in ("shim", "refused", "connection"))
    texts = all(isinstance(data.get(k), str) for k in ("stamp", "src_root"))
    kinds = isinstance(data.get("swap"), bool) and type(data.get("restart", 0)) is int
    return data if late and texts and kinds else None


def survey(repo: Path | str) -> tuple[list[dict], list[int], int]:
    """What the registry says of the shims that run now: their records, the pids of those whose
    record is damaged or cannot be read, and how many were not looked at (at most `MAX_RECORDS`
    are). No registry is no shim; one that cannot be listed raises OSError."""
    where = Path(repo) / REGISTRY
    try:
        with os.scandir(where) as entries:
            pids = [_pid_of(e.name) for e in entries]
    except FileNotFoundError:
        return [], [], 0
    running = sorted(p for p in pids if p and _alive(p))
    found: list[dict] = []
    unread: list[int] = []
    for pid in running[:MAX_RECORDS]:
        try:
            data = _read(where / f"{pid}.json", pid)
        except FileNotFoundError:
            continue  # it ended just now
        if data is None:
            unread.append(pid)
        else:
            found.append(data)
    return found, unread, max(0, len(running) - MAX_RECORDS)


def records(repo: Path | str) -> list[dict]:
    """The records of the shims still running, for a courtesy: what cannot be read is left out,
    and nothing raises (`survey` tells the difference)."""
    try:
        return survey(repo)[0]
    except OSError:
        return []


def record_worker(shim, worker) -> None:
    """Register `worker` as the one `shim` now serves with (called once it IS current). None: say
    again what the last one started on, with the shim's news (`restart.refused`)."""
    with _RECORDING:  # a swap and the reader may both have news: one file, the last news last
        if worker is not None:
            vars(shim)["served_src"] = worker.src.files
        files = vars(shim).get("served_src")
        if files is not None:
            swap = bool(shim.lim["stale_swap"])
            r = shim.restart
            may = shim.lim["hard_restart"]
            conn = shim.connection
            record(shim.repo, shim.src_root, files, swap, shim.own, r.refused, may, conn)


def note_own(shim) -> bool:
    """Whether the shim's own code changed since it started (logged once): a worker swap cannot
    bring that in, so the client must start a new shim."""
    now = stamp(own_scan(shim.src_root))
    old = now != stamp(shim.own)
    willing = shim.restart.willing(now)
    if old and not shim.own_said:
        todo = "restart your agent to run the new shim"
        if willing:
            todo = "it restarts itself once idle"
        elif shim.restart.waits():
            todo = "it restarts itself after `ddflow upgrade --apply`"
        log(f"the shim's own code changed: {todo}")
    shim.own_said = shim.own_said or old
    if old and willing:
        shim.restart.noticed(now)
    return old
