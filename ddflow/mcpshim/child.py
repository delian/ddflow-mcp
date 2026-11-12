"""One worker child of the shim: its pipes, its reader thread and what its hello said.

Stdlib only. The reader hands every frame to the shim and reports the child's exit.
"""

from __future__ import annotations

import subprocess
import threading
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from . import proto as WP
from .wire import log, read_line

if TYPE_CHECKING:
    from .shim import Shim


class Worker:
    """One worker child: its pipes, its reader thread and what its hello said."""

    def __init__(self, shim: Shim, argv: list[str], env: Mapping[str, str] | None):
        self.shim = shim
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
            if frame is not None:
                self.shim.on_frame(self, frame)
        self.shim.on_exit(self)

    def send(self, frame: dict[str, Any]) -> bool:
        with self.wlock:
            try:
                self.proc.stdin.write(WP.encode(frame))
                self.proc.stdin.flush()
                return True
            except (OSError, ValueError):
                return False

    def kill(self) -> None:
        try:
            self.proc.kill()
        except OSError:
            pass

    def reap(self) -> None:
        for pipe in (self.proc.stdin, self.proc.stdout):
            try:
                pipe.close()
            except (OSError, ValueError):
                pass
        try:
            self.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.kill()
