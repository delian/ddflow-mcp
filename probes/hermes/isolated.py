"""A probe container whose network limit is enforced from OUTSIDE it (HR-probes-mcp).

The earlier batch firewalled itself with `iptables` and `NET_ADMIN` inside the container: a boundary the
probe could undo. This one needs no privilege on the host and none in the container:

* the container joins a docker ``--internal`` network (created by the user's own docker access): it has
  no route to the internet or the LAN at all;
* a tiny host-side `Forwarder`, bound to that network's bridge address, carries TCP bytes to ONE
  host and port (the model endpoint): the only thing the container can reach is that listener;
* it runs as a non-root user with every capability dropped, no environment and ONE mount (the empty
  probe directory);
* the PyPI-needing install and warm-up are image BUILD layers (`dockerfile`), so the run container never
  needs the internet; the image is removed afterwards.
"""

from __future__ import annotations

import socket
import threading
from pathlib import Path

#: Not root; owns the warmed Hermes data root inside the image.
UID = 10001


def network_argv(name: str) -> list[str]:
    return ["docker", "network", "create", "--internal", name]


def run_argv(name: str, probe_dir: Path, *, image: str, network: str) -> list[str]:
    return [
        "docker", "run", "-d", "--name", name,
        "--network", network, "--user", f"{UID}:{UID}",
        "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
        "--memory", "8g", "--pids-limit", "4096",
        "-v", f"{probe_dir}:/probe", "-w", "/probe", image, "sleep", "infinity",
    ]  # fmt: skip


def dockerfile(commit: str) -> str:
    """The image: Hermes at ``commit`` installed and its data root warmed AS the probe user, with the
    network open (this is the only step that needs PyPI)."""
    return f"""FROM ubuntu:22.04
RUN apt-get update -qq && apt-get install -y -qq curl git ca-certificates bc xz-utils python3 libatomic1 \\
    && rm -rf /var/lib/apt/lists/*
RUN useradd -m -u {UID} probe
COPY install.sh /tmp/install.sh
USER probe
ENV HOME=/home/probe
RUN bash /tmp/install.sh --commit {commit} > /tmp/install.log 2>&1
ENV PATH=/home/probe/.local/bin:$PATH
RUN HERMES_HOME=/home/probe/hwarm hermes chat --oneshot -Q -q hi > /tmp/warm.out 2>&1; true
"""


class Forwarder:
    """Carry TCP bytes from ``listen`` to ONE fixed ``target``; it speaks no protocol and takes no
    instruction from a client, so the container can reach nothing else through it."""

    def __init__(
        self,
        listen_host: str,
        listen_port: int,
        target_host: str,
        target_port: int,
        connect_timeout: float = 30.0,
    ) -> None:
        if not target_host or not 0 < target_port < 65536:
            raise ValueError("the forwarder needs ONE target host and port")
        self.target = (target_host, target_port)
        self.connect_timeout = connect_timeout
        self._srv = socket.socket()
        self._srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._srv.bind((listen_host, listen_port))
        self._srv.listen(16)
        self.port = self._srv.getsockname()[1]
        self._stop = threading.Event()

    def start(self) -> None:
        threading.Thread(target=self._accept, daemon=True).start()

    def stop(self) -> None:
        self._stop.set()
        self._srv.close()

    def _accept(self) -> None:
        while not self._stop.is_set():
            try:
                client, _ = self._srv.accept()
            except OSError:
                return
            threading.Thread(target=self._carry, args=(client,), daemon=True).start()

    def _carry(self, client: socket.socket) -> None:
        try:
            up = socket.create_connection(self.target, timeout=self.connect_timeout)
            up.settimeout(
                None
            )  # the 30 s bounds the CONNECT only: a reasoning model may be silent far longer
        except OSError:
            client.close()
            return
        open_dirs = [2]
        lock = threading.Lock()
        for a, b in ((client, up), (up, client)):
            threading.Thread(target=self._pipe, args=(a, b, open_dirs, lock), daemon=True).start()

    @staticmethod
    def _pipe(
        src: socket.socket, dst: socket.socket, open_dirs: list[int], lock: threading.Lock
    ) -> None:
        """Copy one direction. An end-of-stream half-closes the other side (the reply may still be
        coming); both sockets are closed when both directions are done, or at once on an error."""
        failed = False
        try:
            while data := src.recv(65536):
                dst.sendall(data)
            dst.shutdown(socket.SHUT_WR)
        except OSError:
            failed = True
        with lock:
            open_dirs[0] -= 1
            done = failed or open_dirs[0] == 0
        if done:
            for sk in (src, dst):
                try:
                    sk.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                sk.close()
