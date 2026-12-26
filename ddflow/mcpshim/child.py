"""One worker child of the shim: its pipes, its reader thread and what its hello said.

Stdlib only. The reader hands every frame to the shim and reports the child's exit.
"""

from __future__ import annotations

import contextlib
import subprocess
import threading
from collections.abc import Mapping
from typing import Any, Protocol

from . import proto as WP
from .stale import Source
from .wire import log, read_line


class Shim(Protocol):
    """What a worker needs of the shim that owns it (the shim imports this module, so the
    type is named here rather than imported back)."""

    lim: dict[str, Any]

    src_root: Any

    def on_frame(self, worker: Any, frame: dict[str, Any]) -> None: ...

    def on_exit(self, worker: Any) -> None: ...


class Worker:
    """One worker child: its pipes, its reader thread and what its hello said."""

    def __init__(self, shim: Shim, argv: list[str], env: Mapping[str, str] | None):
        self.shim = shim
        self.src = Source(shim.src_root)  # what the source held BEFORE the child imports it
        self.proc = subprocess.Popen(  # fixed argv, no shell, stderr is the client's log
            argv,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=dict(env) if env is not None else None,
        )
        self.dead = False
        self.ready = threading.Event()
        self.worker_proto: Any = None
        self.digest = ""  # the interface digest its hello named
        self.wlock = threading.Lock()
        self.reader = threading.Thread(target=self._read, name="ddflow-shim-reader", daemon=True)
        self.reader.start()

    def _read(self) -> None:
        limit = self.shim.lim["max_line_bytes"]
        while True:
            try:
                line, big = read_line(self.proc.stdout, limit)
            except (OSError, ValueError):
                break
            if line is None:
                break
            if big:
                log("a worker line was over the size limit; stopping that worker")
                self.kill()
                break
            try:
                frame = WP.decode(line)
            except WP.ProtocolError as exc:
                log(f"ignored a bad worker frame ({exc.code})")
                continue
            if frame is None:
                continue
            try:
                self.shim.on_frame(self, frame)
            except Exception as exc:  # one bad frame never ends the reader (and so every call)
                log(f"a worker frame could not be handled ({type(exc).__name__})")
        self.shim.on_exit(self)

    def send(self, frame: dict[str, Any]) -> bool:
        """Write one frame. A worker that stops reading for `hello_timeout_s` is killed, which
        breaks the pipe and fails the write: a wedged worker never wedges the shim."""
        line = WP.encode(frame)  # encoding is not part of the stall
        guard, finished = threading.Lock(), []

        def stalled() -> None:
            with guard:
                if not finished:
                    self.kill()

        with self.wlock:
            timer = threading.Timer(self.shim.lim["hello_timeout_s"], stalled)
            timer.daemon = True
            timer.start()
            try:
                self.proc.stdin.write(line)
                self.proc.stdin.flush()
                return True
            except (OSError, ValueError):
                return False
            finally:
                with guard:
                    finished.append(True)
                timer.cancel()

    def kill(self) -> None:
        try:
            self.proc.kill()
        except OSError:
            pass

    def reap(self) -> None:
        """Close the pipes and collect the child (call it once the child is dead or killed)."""
        if self.proc.poll() is None:  # a write blocked on a live child ends once it is killed
            self.kill()
        if self.wlock.acquire(timeout=5):  # not under a send in progress
            try:
                self.proc.stdin.close()
            except (OSError, ValueError):
                pass
            finally:
                self.wlock.release()
        if threading.current_thread() is not self.reader:
            self.reader.join(5)  # it ends at EOF once the child is gone: never close under a read
        try:
            self.proc.stdout.close()
        except (OSError, ValueError):
            pass
        for _ in range(2):  # a child that ignores the pipe closing is killed, then collected
            try:
                self.proc.wait(timeout=5)
                return
            except subprocess.TimeoutExpired:
                self.kill()
        log("a worker did not exit after it was killed")


class Check:
    """One run of `launch` (a fixed argv, no shell) that is asked one thing and must end by itself.
    Whoever started it may `end` it at any time, from any thread."""

    def __init__(self, launch: list[str], env: Mapping[str, str]):
        self.proc = subprocess.Popen(
            launch,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=dict(env),
        )

    def ask(self, text: str, timeout: float) -> tuple[int, str, str] | None:
        """`text` is its whole input: its exit code, output and error output. None: it did not end
        in `timeout` seconds and was ended."""
        try:
            out, err = self.proc.communicate(text, timeout=timeout)
        except subprocess.TimeoutExpired:
            self.end()
            with contextlib.suppress(subprocess.TimeoutExpired):  # a child of it holds the pipe
                self.proc.communicate(timeout=5)
            return None
        return self.proc.returncode, out, err

    def end(self) -> None:
        self.proc.kill()
