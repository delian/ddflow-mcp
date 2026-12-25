"""The `ddflow-mcp` shim (SU-shim): holds the client's stdio connection while a worker serves it.

    ddflow-mcp [--repo PATH] [--version]            (DDFLOW_MCP_SHIM=0: the previous in-process entry)

The shim is stdlib only (plus `ddflow.mcpshim` and the package version) and small on purpose: it
owns line framing, JSON-RPC routing and the worker child, so a worker can die or be replaced
under a live connection. It answers `ping` itself, and `initialize`, `tools/list` and
`prompts/list` from the interface snapshot (`mcpshim.snapshot`) when that is fresh, written for
this client and the newest protocol, without starting a worker. Everything else is forwarded to
a worker over `mcpshim.proto` frames with the connection's state attached; the client's JSON-RPC
id rides inside the message untouched and only the frame id is the shim's own, so ids can never
collide. A worker that exits, hangs at its hello, speaks another protocol major or sends an
oversize line costs the calls it was serving a TYPED error (`error.data.ddflow.code`), never the
connection; restarts are bounded by `restart_max` per `restart_window_s`.

Limits come from the snapshot's `limits` (the worker writes the `[mcp]` knobs there), clamped to
`CEILINGS`; `DEFAULTS` are only the fallback before any snapshot exists. Nothing a client or a
worker sends is ever written to the log: it says what happened, never what was in the message.
Modern-era (`_meta` protocol version) requests and `server/discover` always go to the worker.
"""

from __future__ import annotations

import json
import math
import os
import sys
import threading
import time
from collections import deque
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .. import __version__
from . import announce as A
from . import fresh as F
from . import proto as WP
from . import retire as RT
from . import snapshot as S
from . import stale as ST
from . import swap as SW
from .child import Worker
from .limits import CEILINGS, DEFAULTS, clamp, limits_for  # noqa: F401
from .responses import (
    commit_client_response,
    deliver_response,
    expect_client_response,
    notification_allowed,
)
from .wire import (  # noqa: F401
    INCOMPATIBLE,
    OVERSIZE_PENDING,
    WORKER_LOST,
    WORKER_UNAVAILABLE,
    discard_line,
    fail,
    find_repo,
    log,
    lost,
    read_line,
)
from .writing import write_json

FALLBACK_ENV = "DDFLOW_MCP_SHIM"  # "0": run the previous entry (`ddflow.surfaces.mcp`) instead
META_VERSION = "io.modelcontextprotocol/protocolVersion"
#: Methods that may change something. The shim cannot tell which tools only read: all count.
WRITES = ("tools/call",)


def _no_constant(name: str) -> None:
    raise ValueError(f"{name} is not JSON")


class Shim:
    def __init__(
        self,
        repo: Path,
        worker_argv: list[str],
        *,
        limits: Mapping[str, Any] | None = None,
        env: Mapping[str, str] | None = None,
        called_from: Path | None = None,
        src_root: Path | None = None,
        own: ST.Scan | None = None,
    ):
        self.repo, self.argv, self.env = Path(repo), worker_argv, env
        self.lim = {**DEFAULTS, **clamp(dict(limits or {}))}
        self.called_from = Path(called_from) if called_from else self.repo
        self.lock = threading.RLock()
        self.cv = threading.Condition(self.lock)
        self.spawn_lock = threading.Lock()
        self.out_lock = threading.RLock()
        self.out: Any = None
        self.gone = False
        self.worker: Worker | None = None
        self.retiring: list[Worker] = []  # replaced, still finishing calls (mcpshim.retire)
        self.starts: deque[float] = deque()
        self.fatal: dict[str, Any] | None = None  # sticky: the worker's protocol is not ours
        self.pending: dict[int, tuple[Any, bool, str, Worker]] = {}
        self._cancelled: set[int] = set()  # tombstones suppress notes after cancelled answers too
        self._cancelled_completed_clients: dict = {}
        self._awaiting_client_replies: dict = {}
        self._committed_client_responses = set()
        self.next_rid = 1
        self.protocol = ""
        self.client_info: dict[str, str] = {}
        self.connection = f"shim:{os.getpid()}:{time.time_ns()}"  # one, across its workers
        self.snapshot: dict[str, Any] | None = None
        self.version = __version__  # what a snapshot must have been written by (fresh.servable)
        self.src_root = Path(src_root) if src_root else ST.package_root()
        self.own = ST.own_scan(self.src_root) if own is None else own  # the code this shim runs
        self.own_said = False
        self.src_checked = float("-inf")  # monotonic time of the last source look
        self.stale_refusal: tuple[dict[str, Any], Any] | None = None

    def write(self, obj: dict[str, Any]) -> None:
        write_json(self, obj)

    def run(self, stdin: Any, stdout: Any) -> int:
        self.out = stdout
        try:
            while not self.gone:
                line, big = read_line(stdin, self.lim["max_line_bytes"])
                if line is None:
                    break
                if big:  # say so at once, then skip the rest of that line
                    self.write(fail(None, -32600, "frame too large", "frame_too_large"))
                    if big == OVERSIZE_PENDING:
                        discard_line(stdin)
                elif line.strip():
                    try:
                        self.handle(line)
                    except Exception as exc:  # never the connection: say what kind, not what
                        log(f"internal error ({type(exc).__name__})")
        finally:
            self.shutdown()
            ST.forget(self.repo)
        return 0

    def decode(self, line: str) -> dict[str, Any] | None:
        try:
            msg = json.loads(line, parse_constant=_no_constant)
        except (ValueError, RecursionError):
            self.write(fail(None, -32700, "parse error", "parse_error"))
            return None
        if isinstance(msg, dict) and isinstance(msg.get("method"), str):
            rid = msg.get("id")
            if "id" not in msg or not (
                isinstance(rid, (dict, list, bool))
                or (isinstance(rid, float) and not math.isfinite(rid))
            ):
                return msg
            self.write(fail(None, -32600, "invalid request id", "invalid_request"))
        elif not (isinstance(msg, dict) and ("result" in msg or "error" in msg)):
            self.write(fail(None, -32600, "invalid request", "invalid_request"))
        return None  # (a client's own answer is dropped: this server asks it nothing)

    def handle(self, line: str) -> None:
        msg = self.decode(line)
        if msg is None:
            return
        try:
            A.of(self).intercept(msg) or self.route(msg)
        except Exception as exc:  # the caller is owed an answer: say what kind, never what
            log(f"internal error ({type(exc).__name__})")
            if "id" in msg:
                self.write(fail(msg["id"], -32603, "internal error in the ddflow shim", "internal"))

    def route(self, msg: dict[str, Any]) -> None:
        method, has_id, cid, params = msg["method"], "id" in msg, msg.get("id"), msg.get("params")
        meta = params.get("_meta") if isinstance(params, dict) else None
        modern = isinstance(meta, dict) and META_VERSION in meta
        if method in ("notifications/cancelled", "notifications/initialized") and not has_id:
            return self.cancel(params) if method.endswith("cancelled") else None
        if method == "ping" and has_id:
            return self.write({"jsonrpc": "2.0", "id": cid, "result": {}})
        if method == "initialize" and has_id and isinstance(params, dict) and not modern:
            return self.initialize(msg, params)
        if method in ("tools/list", "prompts/list") and has_id and self.snapshot and not modern:
            reply = S.tools_list_result if method == "tools/list" else S.prompts_list_result
            return self.write({"jsonrpc": "2.0", "id": cid, "result": reply(self.snapshot)})
        self.forward(msg, cid, has_id, method)

    def cancel(self, params: Any) -> None:
        if not isinstance(params, dict) or "requestId" not in params:
            return
        want = params["requestId"]
        with self.lock:
            try:
                pending_reply = want in self._awaiting_client_replies or any(
                    entry[0] == want and entry[1] for entry in self.pending.values()
                )
            except TypeError:
                pending_reply = False
            for rid, (cid, has_id, _m, _w) in tuple(self.pending.items()):
                if rid in self._committed_client_responses:
                    continue  # a committed emission may finish after its cancel arrives
                if has_id and cid == want and not isinstance(want, bool):
                    self.pending[rid] = (cid, False, _m, _w)
                    self._cancelled.add(rid)
                    if pending_reply:
                        self._cancelled_completed_clients.setdefault(cid, set()).add(rid)
            if not isinstance(want, bool) and pending_reply:
                uncommitted = (
                    self._awaiting_client_replies.get(want, set())
                    - self._committed_client_responses
                )
                if uncommitted:
                    self._cancelled_completed_clients.setdefault(want, set()).update(uncommitted)

    def initialize(self, msg: dict[str, Any], params: dict[str, Any]) -> None:
        info = params.get("clientInfo")
        self.client_info = {
            k: v[:200]
            for k, v in (info if isinstance(info, dict) else {}).items()
            if k in ("name", "version", "title") and isinstance(v, str)
        }
        self.snapshot = None
        want = params.get("protocolVersion")
        data = self.servable(want)
        if data is None:
            return self.forward(msg, msg["id"], True, "initialize")
        self.snapshot = data
        reply = S.initialize_result(data, want)
        self.protocol = reply["protocolVersion"]
        self.write({"jsonrpc": "2.0", "id": msg["id"], "result": reply})

    def servable(self, want: Any) -> dict[str, Any] | None:
        return F.servable(self, want)

    def ensure_worker(self) -> tuple[Worker | None, dict[str, Any] | None]:
        with self.spawn_lock:
            if self.fatal:
                return None, self.fatal
            w = self.worker
            if w is not None and not w.dead:
                return w, None
            now = time.monotonic()
            while self.starts and now - self.starts[0] > self.lim["restart_window_s"]:
                self.starts.popleft()
            if len(self.starts) >= self.lim["restart_max"] + 1:
                return None, fail(
                    None,
                    WORKER_UNAVAILABLE,
                    "ddflow's worker keeps stopping, so it is not restarted again for now: "
                    "retry later or restart your agent",
                    "worker_unavailable",
                    retry=False,
                )
            self.starts.append(now)
            try:
                w = Worker(self, self.argv, self.env)
            except OSError as exc:
                log(f"could not start a worker ({type(exc).__name__})")
                return None, fail(
                    None,
                    WORKER_UNAVAILABLE,
                    "ddflow's worker could not be started",
                    "worker_unavailable",
                    retry=False,
                )
            log("worker started")
            with self.lock:
                self.worker = w
            w.send(WP.hello())
            if not w.ready.wait(self.lim["hello_timeout_s"]) or w.dead:
                w.kill()
                return None, fail(
                    None,
                    WORKER_UNAVAILABLE,
                    "ddflow's worker did not become ready: retry the call",
                    "worker_unavailable",
                    retry=True,
                )
            if w.worker_proto != WP.PROTO_MAJOR:
                w.kill()
                self.fatal = fail(
                    None,
                    INCOMPATIBLE,
                    "ddflow was upgraded under this session and its worker speaks another "
                    "protocol: restart your agent",
                    "incompatible_worker_proto",
                    restart_agent=True,
                )
                return None, self.fatal
            ST.record_worker(self, w)
            return w, None

    def conn(self) -> dict[str, Any]:
        with self.lock:  # calls a replaced worker still serves count against this connection's cap
            retiring = sum(entry[3] is not self.worker for entry in self.pending.values())
        return {
            "protocol": self.protocol,
            "client_info": dict(self.client_info),
            "connection": self.connection,
            "agent": "",
            "called_from": str(self.called_from),
            "retiring_calls": retiring,
        }

    def forward(self, msg: dict[str, Any], cid: Any, has_id: bool, method: str) -> None:
        # (a notification just follows the current worker)
        if has_id and (bad := F.freshen(self)) is not None:
            return self.write({**bad, "id": cid})
        w, bad = self.ensure_worker()
        if bad is not None or w.dead:
            if has_id:
                with self.lock:
                    rid, self.next_rid = self.next_rid, self.next_rid + 1
                    expect_client_response(self, cid, rid)
                commit_client_response(
                    self, cid, rid, dict(bad, id=cid) if bad is not None else lost(cid), has_id
                )
            return
        with self.lock:
            rid, self.next_rid = self.next_rid, self.next_rid + 1
            live = not w.dead  # EOF may have arrived after the initial fast-path check
            expect_client_response(self, cid, rid)
            if live:
                self.pending[rid] = (cid, has_id, method, w)
        if not live:
            commit_client_response(self, cid, rid, bad or lost(cid), has_id)
            return
        if not w.send(WP.request(rid, msg, self.conn())):
            with self.lock:
                # Do not duplicate a lost() reply already owned by an EOF handler.
                own_pending = self.pending.pop(rid, None)
                self._cancelled.discard(rid)
            w.kill()
            if own_pending is not None:
                commit_client_response(self, cid, rid, lost(cid, method in WRITES), has_id)

    def on_frame(self, w: Worker, frame: dict[str, Any]) -> None:
        kind = frame["t"]
        if kind == "hello":
            w.worker_proto, w.digest = frame.get("worker_proto"), str(frame.get("digest", ""))
            w.ready.set()
        elif kind == "note":
            msg = frame["msg"]
            if msg.get("method") == SW.METHOD and "id" not in msg:  # a worker asks for a swap
                SW.start(self, w)
            elif isinstance(msg.get("method"), str) and "id" not in msg:  # a notification only
                with self.out_lock:
                    if notification_allowed(self, frame, w):
                        # Emit under out_lock without holding the cancellation lock during client I/O.
                        self.write(msg)
            else:
                log("dropped a worker note that was not a notification")
        elif kind in ("res", "error"):
            deliver_response(self, w, frame)

    def on_exit(self, w: Worker) -> None:
        with self.cv:
            w.dead = True
            if self.worker is w:
                self.worker = None
            orphans = [(r, e) for r, e in self.pending.items() if e[3] is w]
            self._cancelled.difference_update(r for r, _ in orphans)
            for rid, _ in orphans:
                del self.pending[rid]
            self.cv.notify_all()
        w.ready.set()
        for rid, (cid, has_id, method, _w) in orphans:
            commit_client_response(self, cid, rid, lost(cid, method in WRITES), has_id)

    def shutdown(self) -> None:
        RT.shutdown(self)


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if os.environ.get(FALLBACK_ENV) == "0":  # one-line fallback to the previous entry
        os.execv(sys.executable, [sys.executable, "-m", "ddflow.surfaces.mcp", *args])
        return 1  # preserved for mocked execv and legacy callers; real execv never returns
    if "--version" in args:
        sys.stdout.write(__version__ + "\n")
        return 0
    if "--repo" in args and args.index("--repo") == len(args) - 1:
        sys.stderr.write("ddflow-mcp: --repo needs a path\n")
        return 2
    own = ST.own_scan(ST.package_root())  # before anything slow: what was just imported
    repo_arg = args[args.index("--repo") + 1] if "--repo" in args else ""
    for stream in (sys.stdin, sys.stdout):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError, OSError):
            pass
    env = dict(os.environ)
    start = Path(repo_arg or env.get("DDFLOW_REPO") or Path.cwd())
    repo = find_repo(start, {"DDFLOW_REPO": str(start)})
    argv_w = [sys.executable, "-m", "ddflow.surfaces.worker", "--repo", str(repo)]
    shim = Shim(repo, argv_w, limits=limits_for(repo), env=env, called_from=start, own=own)
    return shim.run(sys.stdin, sys.stdout)


if __name__ == "__main__":
    sys.exit(main())
