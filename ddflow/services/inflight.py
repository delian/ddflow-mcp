"""The registry of gate runs in flight (SEG-inflight-registry): a later request for the SAME
result key waits for the running one and takes its result instead of starting a duplicate suite.

The key is the `resultcache` key (code tree, gate, command, Python, lock files, env), so two
requests share only when everything a result depends on is identical, never across trees or
projects. The registry lives beside the result cache, under ``.ddflow/local/inflight`` of the
PRIMARY checkout, one set of files per key:

* ``<key>.lock``: held with an flock by the process that RUNS the key. The kernel frees it when
  that process dies, so a killed owner never blocks anyone and no pid check can be wrong;
* ``<key>.json``: who runs it (pid, token, who, started), for the wait text and for `entries`;
* ``<key>.result.json``: the owner's outcome and evidence, written before the lock is given
  back and tied to the owner's token, so a waiter never takes the result of an earlier run.

A waiter polls the lock every ``[inflight].poll_s`` for at most ``[inflight].wait_s``. When the
lock frees it takes the result if one carries the token of the run it waited for (``passed`` and
``failed`` alike: the first run's failure is shown to every waiter); with none (the owner died or
ended `unavailable`) it becomes the owner and runs the gate itself. Entries of dead owners and
results past ``[inflight].stale_s`` are removed by `prune`."""

from __future__ import annotations

import contextlib
import json
import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..adapters import entropy as ENTROPY
from ..adapters import git as G
from ..adapters import proc as PROC
from ..adapters.clock import DEFAULT as CLOCK
from ..infra import fsio
from ..infra import worktree as W
from . import jobs

DIR = ("inflight",)
#: Outcomes a waiter may take: an ``unavailable`` run says nothing about the tree.
SHARED = ("passed", "failed")
#: Evidence that names a log on the machine of the run (a waiter cites the run instead).
DROPPED = ("output_log", "output_log_host", "output_log_error")
_KEY = re.compile(r"^[0-9a-f]{16,128}$")


def registry_dir(cwd: Path) -> Path:
    return W.repo_root(Path(cwd)) / ".ddflow" / "local" / DIR[0]


def _read(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


@dataclass
class Ticket:
    """What `enter` hands the caller. ``state``: ``owner`` (run it, then `publish`), ``shared``
    (``shared`` holds the owner's outcome and evidence), ``timeout`` (still running after the
    wait: ``holder_note`` names who) or ``off`` (no sharing: key missing or registry disabled;
    run it)."""

    state: str
    key: str = ""
    token: str = ""
    shared: dict[str, Any] | None = None
    holder_note: str = ""
    waited_s: float = 0.0
    _dir: Path | None = field(default=None, repr=False)
    published: bool = field(default=False, repr=False)

    @property
    def owner(self) -> bool:
        return self.state in ("owner", "off")

    def publish(self, outcome: str, evidence: dict[str, Any]) -> None:
        """Hand the owner's result to the waiters (before the lock is given back). Only
        ``passed`` and ``failed`` are shared; best effort: a failed write costs a waiter a run."""
        if self.state != "owner" or self._dir is None or outcome not in SHARED:
            return
        body = {
            "key": self.key,
            "token": self.token,
            "outcome": outcome,
            "created": CLOCK.wall(),
            "evidence": {k: v for k, v in evidence.items() if k not in DROPPED},
        }
        with contextlib.suppress(OSError, TypeError, ValueError):
            fsio.replace_text(
                self._dir / f"{self.key}.result.json", json.dumps(body, default=str), fsync=False
            )
            self.published = True


def shared_evidence(ticket: Ticket) -> dict[str, Any]:
    """The evidence of a gate request served by a run in flight: the owner's evidence with this
    request's own time spent (its wait) and the run named."""
    got = ticket.shared or {}
    ev = {k: v for k, v in (got.get("evidence") or {}).items() if k not in DROPPED}
    run = got.get("run") or {}
    who = run.get("who") or "another run"
    return {
        **ev,
        "elapsed_s": 0.0,
        "shared_elapsed_s": ev.get("elapsed_s"),
        "waited_s": round(ticket.waited_s, 1),
        "shared": True,
        "shared_with": f"{who} (pid {run.get('pid', '?')}, token {ticket.token[:8]})",
        "note": f"shared with the run of {who} that was in flight",
    }


def _takeable(res: dict[str, Any] | None, key: str, seen_token: str, arrival: float) -> bool:
    """Whether ``res`` is the result of the run this request waited for: whole, this key, an
    outcome that is shared, and tied to the token seen (or, when none was seen, made after the
    request arrived)."""
    if (
        res is None
        or res.get("key") != key
        or res.get("outcome") not in SHARED
        or not isinstance(res.get("evidence"), dict)
        or not isinstance(res.get("created"), int | float)
    ):
        return False
    return res.get("token") == seen_token if seen_token else float(res["created"]) >= arrival


def _become_owner(d: Path, key: str, who: str) -> str:
    """Mark ``key`` as run by this process (the lock is held): clear any result of an earlier run
    and write who runs it. Returns the token that ties the coming result to this run."""
    token = ENTROPY.DEFAULT.uuid4().replace("-", "")
    with contextlib.suppress(OSError):
        (d / f"{key}.result.json").unlink(missing_ok=True)
    with contextlib.suppress(OSError, ValueError):
        row = {
            "key": key,
            "token": token,
            "pid": PROC.current_pid(),
            "who": who,
            "started": CLOCK.wall(),
        }
        fsio.replace_text(d / f"{key}.json", json.dumps(row), fsync=False)
    return token


def _folder(cwd: Path, key: str | None, cfg: Any) -> Path | None:
    """The registry's folder, None when nothing is shared: no usable key, the registry is off, or
    there is no project to keep one in."""
    if not key or not _KEY.match(key) or not cfg.inflight.enabled:
        return None
    try:
        d = registry_dir(cwd)
        d.mkdir(parents=True, exist_ok=True)
    except (G.GitError, OSError):
        return None
    return d


@contextlib.contextmanager
def enter(
    cwd: Path,
    key: str | None,
    cfg: Any,
    *,
    who: str = "",
    clock: Any = CLOCK.monotonic,
    sleep: Any = CLOCK.sleep,
    on_tick: Any = None,
) -> Iterator[Ticket]:
    """Ask for ``key``. Yields a `Ticket`; the lock is the owner's for the whole block.
    ``on_tick`` is called at every look of a waiter (a lease heartbeat)."""
    d = _folder(cwd, key, cfg)
    if key is None or d is None:
        yield Ticket("off", key or "")
        return
    lock = d / f"{key}.lock"
    arrival = CLOCK.wall()
    start = clock()
    deadline = start + float(cfg.inflight.wait_s)
    seen_token = ""
    seen_run: dict[str, Any] = {}
    blocked = False
    while True:
        before = _ino(lock)
        stack = contextlib.ExitStack()
        try:
            stack.enter_context(fsio.file_lock(lock, 0, poll_s=0.01))
        except fsio.LockTimeout:
            stack.close()
            blocked = True
            info = _read(d / f"{key}.json") or {}
            if info.get("key") == key:
                seen_token, seen_run = str(info.get("token") or ""), info
            left = deadline - clock()
            if left <= 0:
                note = _holder_note(key, seen_run, float(cfg.inflight.wait_s))
                yield Ticket("timeout", key, holder_note=note, waited_s=clock() - start, _dir=d)
                return
            if on_tick is not None:  # keeps the caller's lease alive while it waits
                on_tick()
            sleep(min(float(cfg.inflight.poll_s), left))
            continue
        except OSError:  # a registry this process may not write: no sharing
            stack.close()
            yield Ticket("off", key)
            return
        shared = None
        with stack:
            if _ino(lock) is None or (before is not None and _ino(lock) != before):
                continue  # `prune` removed this lock file under us: lock the one that is there
            res = _read(d / f"{key}.result.json")
            if blocked and _takeable(res, key, seen_token, arrival):
                shared = {**(res or {}), "run": seen_run}
            else:
                # Nothing to take: the owner died or ended without a result, or nobody ran it.
                token = _become_owner(d, key, who)
                prune(cwd, cfg)
                yield Ticket("owner", key, token, waited_s=clock() - start, _dir=d)
                return
        # Outside the lock: a slow caller must not hold up the other waiters of the key.
        token = str(shared.get("token") or "")
        yield Ticket("shared", key, token, shared, waited_s=clock() - start, _dir=d)
        return


def _holder_note(key: str, run: dict[str, Any], wait_s: float) -> str:
    return (
        f"{key[:12]} is still running ({run.get('who') or 'another run'}, pid "
        f"{run.get('pid', '?')}) after {wait_s:g}s"
    )


def _ino(path: Path) -> int | None:
    """The inode of ``path`` now, or None when it is not there."""
    try:
        return path.stat().st_ino
    except OSError:
        return None


def entries(cwd: Path) -> list[dict[str, Any]]:
    """The runs the registry knows: key, who, pid, started and whether the owner is alive (the
    lock is held), for a status view."""
    d = registry_dir(cwd)
    rows = []
    for p in sorted(d.glob("*.json")):
        if p.name.endswith(".result.json"):
            continue
        info = _read(p) or {}
        key = p.stem
        held = False
        try:
            with fsio.file_lock(d / f"{key}.lock", 0, poll_s=0.01, create=False):
                pass
        except fsio.LockTimeout:
            held = True
        except OSError:
            pass
        pid = info.get("pid")
        rows.append(
            {
                "key": key,
                "who": info.get("who", ""),
                "pid": pid,
                "started": info.get("started"),
                "alive": held and (not isinstance(pid, int) or jobs.alive(pid)),
            }
        )
    return rows


def _old(files: list[Path], now: float, limit: float) -> bool:
    """Whether every one of ``files`` that exists is older than ``limit`` seconds."""
    try:
        return all(now - f.stat().st_mtime > limit for f in files if f.exists())
    except OSError:
        return False


def prune(cwd: Path, cfg: Any) -> None:
    """Remove the entries older than ``stale_s`` whose owner is gone: the row, the result and the
    lock file. A key whose lock is held is never touched, whatever the age of its files."""
    d = registry_dir(cwd)
    now = CLOCK.wall()
    limit = float(cfg.inflight.stale_s)
    for key in {p.name.split(".")[0] for p in d.glob("*.json")} | {
        p.stem for p in d.glob("*.lock")
    }:
        files = [d / f"{key}.json", d / f"{key}.result.json", d / f"{key}.lock"]
        if not _old(files, now, limit):
            continue
        # Under the key's own lock (made if it is gone), so that a request cannot write a fresh
        # row between the age test and the removal; the lock file goes last, and a request that
        # had opened it notices (`enter` compares the inode) and locks the file that is there.
        # The age is read again under the lock: a takeover may have written fresh files since.
        with contextlib.suppress(OSError):
            try:
                with fsio.file_lock(d / f"{key}.lock", 0, poll_s=0.01):
                    if _old(files[:2], CLOCK.wall(), limit):  # not the lock: it is ours now
                        for f in files:
                            f.unlink(missing_ok=True)
            except fsio.LockTimeout:
                continue
