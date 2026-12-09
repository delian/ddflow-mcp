"""The stdio loop and the console-script entry point.

`serve` reads newline-delimited JSON-RPC until EOF and `main` is the `ddflow-mcp` /
`python -m ddflow.surfaces.mcp` entry point. Split out of the old `surfaces/mcp.py` engine.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import queue
import sys
import threading
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Any

from ...adapters import progress_io as PROGRESS_IO
from ...adapters.mcp import StdioServer
from ...api import cap_blas_threads
from ...config import Config
from ...infra import proc as PROC
from ...infra.worktree import observe_boot, repo_root
from .. import mcp_codeskew as _codeskew
from .. import mcp_lifecycle as _lifecycle
from .. import mcp_tasks as _TASKS
from .. import mcp_upgrade as _upgrade
from ..mcp_protocol import SERVER_INFO
from ..mcp_protocol import modern_check as _modern_check
from ..mcp_protocol import modernize as _modernize
from ._offload import _offload, _offloaded
from ._server import Server
from ._snapfast import write_after as _write_snapshot

_END = object()


class _ObservedLines(Iterable[str]):
    """Read ahead WITHOUT invoking calls ahead: the reader only marks queued progress.

    A full queue stops the reader and leaves ordinary transport backpressure in place.
    The handler still receives the original raw strings, so parse and error behavior is
    unchanged. Progress observation is best effort and can never reject the request.
    """

    def __init__(self, lines: Iterable[str], observe: Any, limit: int) -> None:
        self.source = lines
        self.queue: queue.Queue = PROGRESS_IO.bounded_progress_queue(maxsize=limit)  # type: ignore[assignment]

        self.closed = threading.Event()

        def put(item: Any) -> None:
            # A bounded queue whose consumer is gone would block this thread for good.
            while not self.closed.is_set():
                try:
                    self.queue.put(item, timeout=0.5)
                    return
                except queue.Full:
                    continue

        def read() -> None:
            try:
                for raw in lines:
                    if self.closed.is_set():
                        break  # the consumer is gone: observe and keep nothing more
                    if not self._counted_by_source:
                        self.pulled += 1
                    try:
                        msg = json.loads(raw)
                    except (ValueError, RecursionError, TypeError, AttributeError):
                        msg = None
                    if isinstance(msg, dict):
                        with contextlib.suppress(Exception):  # progress never changes wire errors
                            observe(msg)
                    put(raw)
            except (
                OSError,
                ValueError,
                RuntimeError,
            ) as exc:  # the source failed: tell the consumer
                put(exc)
            finally:
                put(_END)

        self.pulled = 0  # lines taken from the source (counted by it, when it can, before taking)
        self.read_lock = getattr(lines, "read_lock", None)
        hook = getattr(lines, "handover", None)
        self._counted_by_source = hook is not None
        if hook is not None:
            hook(self._count)
        self.yielded = 0  # lines the consumer received
        self.thread = threading.Thread(target=read, name="ddflow-mcp-progress-reader", daemon=True)
        self.thread.start()

    def __iter__(self) -> Iterator[str]:
        while (raw := self.queue.get()) is not _END:
            if isinstance(raw, BaseException):
                raise raw
            self.yielded += 1
            yield raw

    def _count(self) -> None:
        self.pulled += 1

    def close(self) -> None:
        """The consumer is gone: let a reader blocked on a full queue end instead of hanging."""
        self.closed.set()

    def idle(self) -> bool:
        """True only when every line the reader took was delivered and the descriptor is drained.

        Counters, not queue emptiness: a line pulled but not yet queued, or pulled and queued
        while the descriptor is probed, makes `pulled` differ from `yielded` or from itself.
        A source without an `idle` probe is never reported idle (only a real stdio session is)."""
        upstream = getattr(self.source, "idle", None)
        before = self.pulled
        if upstream is None or before != self.yielded:
            return False
        return bool(upstream()) and self.pulled == before == self.yielded


def serve(
    repo: Path,
    stdin=None,
    stdout=None,
    *,
    called_from: Path | None = None,
    offload: bool | None = None,
) -> None:
    """Newline-delimited JSON-RPC over stdio, until EOF.

    Nothing may be written to stdout except protocol frames — a stray print corrupts
    the stream and the client sees a hung server. Diagnostics go to stderr.

    `offload` runs the `OFFLOADED` tools in worker processes; by default only a real
    stdio session does, and a caller handing in its own streams gets the plain loop.
    At EOF the loop waits for its workers' answers before returning.
    """
    srv = Server(repo, called_from=called_from)
    _codeskew.arm(
        background=True
    )  # what the code looks like now: the server's start, for `mcp_codeskew`
    _upgrade.adopt(srv)
    # The boot record: remember the current boot id in `.ddflow/local/boot` (never an
    # event, never committed), so the first health pass after this process started can
    # tell it is newer than every pid recorded before it (orphan-recovery.md rows d/e).
    # Best-effort only -- a machine without /proc reports "unknown", never a fake "no
    # reboot", and a failure to write must never corrupt the protocol stream.
    # An unadopted repository gets nothing written: a handshake is a read, and creating
    # `.ddflow/local/` would also make the "is this project adopted?" check answer yes.
    if (Path(repo) / ".ddflow").is_dir():
        with contextlib.suppress(OSError):  # observe_boot swallows everything else itself
            observe_boot(repo)
    # A real stdio session reads its own descriptor, so a re-exec loses no request.
    inp = stdin or _upgrade.stdio_lines()
    outp = stdout or sys.stdout
    if offload is None:
        offload = stdin is None

    transport = StdioServer(
        lambda line: (outp.write(line + "\n"), outp.flush()),
        log=lambda text: print(text, file=sys.stderr),
    )
    notify = transport.notify
    srv.notify = notify
    relays: list = []
    permit = srv._progress_calls.response_permitted
    lines = _ObservedLines(
        inp,
        lambda msg: transport._observe_incoming(msg, srv._progress_observe),
        Config.load(repo).mcp.read_ahead_max,
    )

    def intercept(msg: dict[str, Any], send: Any) -> bool:
        nonlocal relays
        if not (offload and _offloaded(msg)) or _TASKS.wants_worker_task(srv, msg):
            return False
        if not srv._progress_calls.begin(msg, running=True):
            srv._progress_calls.end(msg)  # cancelled while queued: no worker, no answer
            return True
        era = _modern_check(msg)
        if isinstance(era, dict):  # refused before a worker is spent on it
            if not srv._progress_calls.end(msg):
                transport._permitted_notify(era, msg, permit, send)
            return True

        # The worker's answer is already modern (it runs `handle`); this also shapes
        # the replies `_offload` makes itself -- busy, failed to start, no answer.
        def committed(frame: dict[str, Any]) -> None:
            # permission and the one write share the transport's output lock
            transport._permitted_notify(frame, msg, permit, send)

        reply = committed if era is None else lambda f: committed(_modernize("tools/call", f))

        def relay(frame: dict[str, Any]) -> None:
            # Parent queued beats and worker beats share one client-visible counter.
            if (out := srv._progress_relay(msg, frame)) is not None:
                reply(out)

        relays = [r for r in relays if r.is_alive()]
        srv._progress_offloading(msg)  # a neutral beat first: it cannot trail the worker's output
        if (worker := _offload(srv, msg, relay, len(relays))) is not None:
            relays.append(worker)
            srv._progress_offloaded(msg)  # only a worker that really started takes the beats
        return True

    def after() -> None:
        if srv.snapshot_due is not None:  # a live handshake was answered: cache it
            text, srv.snapshot_due = srv.snapshot_due, None
            _write_snapshot(srv, text)
        _act_on_pending(srv, lines, relays)

    try:
        transport.serve(lines, srv.handle, intercept=intercept, after=after, respond=permit)
        for relay in relays:
            relay.join()
    finally:
        lines.close()
        srv._progress_close()


def _act_on_pending(srv, lines, relays) -> None:
    """Exit or re-exec if one is pending and it is safe; decision and act share one exclusion."""
    if not (srv.kill_pending or srv.reexec_pending):
        return
    with _quiesced(lines) as quiet:
        if quiet and _reexec_ready(lines, relays):
            if srv.kill_pending:
                _lifecycle.exit_process()  # a kill (local) or a boot (remote)
            else:
                _upgrade.execute(srv, PROC.replace_process)


@contextlib.contextmanager
def _quiesced(inp) -> Iterator[bool]:
    """Hold the input source's read lock, so the reader cannot take a request between the
    readiness check and the exec/exit. False when the reader is inside a read right now (the
    bytes it takes become a frame, and `after()` runs again for it). A source with no lock
    (a test stream) is always quiet: it never execs."""
    lock = getattr(inp, "read_lock", None)
    if lock is None:
        yield True
        return
    if not lock.acquire(blocking=False):
        yield False
        return
    try:
        yield True
    finally:
        lock.release()


def _reexec_ready(inp, relays) -> bool:
    """May the process replace itself now? Only a real stdio session (`StdinLines`), with no
    offloaded call running and nothing read-but-unserved or waiting on the pipe."""
    idle = getattr(inp, "idle", None)
    return idle is not None and idle() and not any(r.is_alive() for r in relays)


def main(argv: list[str] | None = None) -> int:
    """Console-script entry point: ``ddflow-mcp [--repo PATH]``.

    Kept argument-light on purpose. An MCP client spawns this with no arguments and a
    working directory, so the default path -- resolve the repository from the cwd, and
    from there to the PRIMARY checkout even if the cwd is a linked worktree -- has to
    be the one that needs no configuration. ``DDFLOW_REPO`` overrides for clients that
    spawn servers from a fixed directory.
    """

    cap_blas_threads()
    ap = argparse.ArgumentParser(
        prog="ddflow-mcp",
        description="ddflow MCP stdio server. Add to your agent's MCP config as:\n"
        '  {"mcpServers": {"ddflow": {"command": "uvx", '
        '"args": ["ddflow-mcp"]}}}',
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ap.add_argument(
        "--repo",
        default=os.environ.get("DDFLOW_REPO", ""),
        help="repository root (default: cwd, resolved to the primary checkout)",
    )
    ap.add_argument("--version", action="store_true")
    args = ap.parse_args(argv)
    if args.version:
        print(SERVER_INFO["version"])
        return 0

    start = Path(args.repo) if args.repo else Path.cwd()
    try:
        repo = repo_root(start)
    except Exception:
        # Not a git repository, or git is absent. Serve anyway: `ddflow_doctor` will
        # say so in a way the model can read and relay, which is far more useful than
        # a server that refuses to start and shows the client only "exited 1".
        repo = start.resolve()
    # `start` is passed ON, not discarded. It is the caller's ACTUAL location -- the
    # worktree an agent harness spawned this server in -- and `repo` is deliberately the
    # primary so every worktree shares one event log. Resolving and forgetting meant
    # `claim` over MCP never saw that the caller was already isolated, so worktree
    # ADOPTION was unreachable from the one surface the harnesses it was written for
    # actually drive.
    serve(repo, called_from=_upgrade.called_from() or start)
    return 0
