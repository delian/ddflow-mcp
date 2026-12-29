"""A pre-imported server that forks once per ddflow call, instead of one interpreter per call.

A start of ddflow costs over a CPU second, nearly all of it imports. Off unless
``DDFLOW_TEST_FORK_SERVER=1``; `_cli_helpers` is the one caller, and `try_run` answers None for
whatever a fork could not do like ``python -m ddflow`` does, so that the caller starts a process.

One single-threaded server per test process (xdist worker), per set of the variables the
interpreter itself reads at start. It imports the CLI and nothing a command loads later, then for
each request forks a child with its own process group, stdin, stdout, stderr, working directory,
umask and a fully replaced environment, which runs as ``-m ddflow`` (or ``-c``) and shuts down as
an interpreter does. It ends when the test process does (its control socket closes).

What differs from a process of its own, and so needs a real one: one hash seed per server; the
command line and environment `/proc` shows are the server's; what the CLI imports is loaded before
the command's first line.

Not a part of ddflow: test tooling, standard library alone, no ports or adapters.
"""

from __future__ import annotations

import atexit
import contextlib
import fnmatch
import gc
import importlib.machinery
import io
import json
import locale
import os
import selectors
import signal
import socket
import subprocess
import sys
import threading
import time
import types
from pathlib import Path

ENABLE_ENV = "DDFLOW_TEST_FORK_SERVER"
#: More sets of interpreter variables than this and the rest start processes of their own.
MAX_SERVERS = 4
#: What the server itself starts with, beside the interpreter's variables. Nothing that marks an
#: agent: `/proc` shows a forked child with the server's environment.
_SERVER_KEEPS = ("PATH", "HOME", "TMPDIR")

_servers: dict[tuple, tuple[subprocess.Popen, socket.socket]] = {}
_lock = threading.Lock()

#: Test files whose `run_cli` calls stay processes of their own when the fork server is on
#: (`_cli_server`): they are about startup, imports, signals, terminals, the launch guard, hooks,
#: process identity, or read a ddflow process's command line or environment (lock holders, orphan
#: and lane detection). A single test or module elsewhere says `real_process`.
REAL_PROCESS_FILES = (
    "*broken_pipe*", "*foreign*", "*hook*", "*identity*", "*import_budget*", "*kill*", "*lane*",
    "*latency*", "*launch*", "*lazy*", "*oneshot*", "*orphan*", "*procs*", "*pty*", "*signal*",
    "*spawn*", "*startup*", "*suitelock*", "*terminated*", "test_jobs.py", "test_mcp_load.py",
    "test_approval_request_only_files.py", "test_auto_heartbeat_doctor.py",
    "test_ci_scratch_leftovers.py", "test_companions_verify.py", "test_config_env_guard.py",
    "test_config_write_shadow.py", "test_coresident_visibility.py", "test_export_select.py",
    "test_gate_cancel*.py", "test_gate_run_*.py", "test_gate_timeout_kills_group.py",
    "test_identify_reaches_cli.py", "test_mcp_busy_bound.py", "test_mcp_offload.py",
    "test_mcp_soft_e2e.py", "test_prompt_autocapture.py", "test_restart_finding.py",
    "test_review_checkpoint*.py", "test_review_detach*.py", "test_review_shell_agent_name.py",
    "test_self_upgrade.py", "test_temp_leftovers.py",
)  # fmt: skip


def real_process_file(name: str) -> bool:
    return any(fnmatch.fnmatch(name, pattern) for pattern in REAL_PROCESS_FILES)


def enabled() -> bool:
    return os.environ.get(ENABLE_ENV) == "1" and hasattr(os, "fork")


def _interpreter(env: dict[str, str]) -> dict[str, str]:
    """The variables read when an interpreter starts: a server answers only for its own."""
    return {k: v for k, v in env.items() if k == "LANG" or k.startswith(("PYTHON", "LC_"))}


def _server(env: dict[str, str]) -> socket.socket | None:
    start = _interpreter(env)
    # The owner's pid: a fork of the test process makes servers of its own.
    key = (os.getpid(), sys.executable, *sorted(start.items()))
    with _lock:
        if key in _servers and _servers[key][0].poll() is not None:  # it died: another one
            _servers.pop(key)[1].close()
        if key not in _servers:
            if sum(k[0] == os.getpid() for k in _servers) >= MAX_SERVERS:
                return None
            mine, theirs = socket.socketpair()
            began = {k: env[k] for k in _SERVER_KEEPS if k in env}
            proc = subprocess.Popen(
                [sys.executable, str(Path(__file__).resolve()), str(theirs.fileno())],
                env={**began, **start},
                cwd="/",
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                pass_fds=(theirs.fileno(),),
            )
            theirs.close()
            if not _servers:  # here, not at import: the server script has none to stop
                atexit.register(stop)
            _servers[key] = (proc, mine)
        return _servers[key][1]


def stop() -> None:
    """End this process's servers."""
    with _lock:
        for key in [k for k in _servers if k[0] == os.getpid()]:
            proc, control = _servers.pop(key)
            control.close()
            proc.wait()


def _shadows(cwd: str) -> bool:
    """Would ``-m ddflow`` find a ``ddflow`` of the working directory first?"""
    return any(os.path.exists(os.path.join(cwd, name)) for name in ("ddflow", "ddflow.py"))


def try_run(
    args: list[str],
    *,
    cwd: str,
    env: dict[str, str],
    pythonpath: str,
    stdin: str | None,
    timeout: float,
) -> subprocess.CompletedProcess | None:
    """`subprocess.run([python, *args], capture_output=True, text=True, ...)` through the server,
    or None where only a process of its own answers the same: another program, another import
    path, or a ``ddflow`` in the working directory, which ``-m`` would import first."""
    if args[:2] != ["-m", "ddflow"] and args[:1] != ["-c"]:
        return None
    if env.get("PYTHONPATH") != pythonpath or _shadows(cwd):
        return None
    control = _server(env)
    if control is None:
        return None
    mask = os.umask(0)
    os.umask(mask)
    job = {"args": args, "cwd": cwd, "env": env, "umask": mask}
    code, out, err = _call(control, job, stdin, timeout, [sys.executable, *args])
    return subprocess.CompletedProcess([sys.executable, *args], code, _decoded(out), _decoded(err))


def _decoded(data: bytes) -> str:
    """As ``text=True`` reads a pipe: the locale's encoding, universal newlines."""
    return io.TextIOWrapper(io.BytesIO(data), encoding=locale.getpreferredencoding(False)).read()


class _Call:
    """One request: its ends of the child's pipes, and what came through them."""

    def __init__(self, stdin: str | None) -> None:
        self.reply, self.theirs = socket.socketpair()
        self.out, out_w = os.pipe()
        self.err, err_w = os.pipe()
        if stdin is None:  # the caller's own, as `subprocess.run` leaves it
            in_r, self.into = _own_stdin(), -1
        else:
            in_r, self.into = os.pipe()
        self.child = [in_r, out_w, err_w]
        self.left = memoryview(b"" if stdin is None else _encoded(stdin))
        self.got = {self.out: bytearray(), self.err: bytearray()}
        self.said = bytearray()
        self.pid, self.code = 0, None
        self.waiting = selectors.DefaultSelector()

    def send(self, control: socket.socket, job: dict) -> None:
        try:
            socket.send_fds(control, [b"x"], [self.theirs.fileno(), *self.child])
        finally:
            self.theirs.close()
            for fd in self.child:
                os.close(fd)
        self.reply.sendall(json.dumps(job).encode())
        self.reply.shutdown(socket.SHUT_WR)
        for readable in (self.out, self.err, self.reply):
            self.waiting.register(readable, selectors.EVENT_READ)
        if self.into >= 0:
            os.set_blocking(self.into, False)
            self.waiting.register(self.into, selectors.EVENT_WRITE)

    def pump(self, timeout: float, cmd: list[str]) -> None:
        """Until both pipes and the server have nothing more to say."""
        end = time.monotonic() + timeout
        while self.waiting.get_map():
            remaining = end - time.monotonic()
            if remaining <= 0:
                out, err = bytes(self.got[self.out]), bytes(self.got[self.err])
                raise subprocess.TimeoutExpired(cmd, timeout, out, err)
            for key, _ in self.waiting.select(remaining):
                if key.fileobj is self.reply:
                    self._answer()
                elif key.fd == self.into:
                    self._feed()
                else:
                    chunk = os.read(key.fd, 65536)
                    self.got[key.fd] += chunk
                    if not chunk:
                        self.waiting.unregister(key.fd)

    def _answer(self) -> None:
        chunk = self.reply.recv(4096)
        self.said += chunk
        for line in self.said.split(b"\n")[:-1]:
            answer = json.loads(line)
            self.pid = answer.get("pid", self.pid)
            self.code = answer.get("code", self.code)
        if not chunk:
            self.waiting.unregister(self.reply)

    def _feed(self) -> None:
        try:
            self.left = self.left[os.write(self.into, self.left[:65536]) :]
        except BrokenPipeError:
            self.left = self.left[:0]
        if not self.left:
            self._shut()

    def _shut(self) -> None:
        self.waiting.unregister(self.into)
        os.close(self.into)
        self.into = -1

    def close(self) -> None:
        """Free the pipes, and kill the child's process group if it has not ended."""
        if self.pid and self.code is None:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(self.pid, signal.SIGKILL)
        self.waiting.close()
        self.reply.close()
        for fd in (self.out, self.err, self.into):
            if fd >= 0:
                os.close(fd)


def _encoded(text: str) -> bytes:
    """As ``text=True`` writes a pipe: the locale's encoding."""
    return text.encode(locale.getpreferredencoding(False))


def _call(
    control: socket.socket, job: dict, stdin: str | None, timeout: float, cmd: list[str]
) -> tuple[int, bytes, bytes]:
    call = _Call(stdin)
    try:
        call.send(control, job)
        call.pump(timeout, cmd)
        if call.code is None:
            raise AssertionError(f"the fork server gave no exit code for {cmd[1:]}")
        return call.code, bytes(call.got[call.out]), bytes(call.got[call.err])
    finally:
        call.close()


def _own_stdin() -> int:
    try:
        return os.dup(0)
    except OSError:
        return os.open(os.devnull, os.O_RDONLY)


# -- the server ------------------------------------------------------------------------------


def _serve(control: socket.socket) -> tuple[dict, list[int]] | None:
    """Fork for each request. Returns in a child, with its job and stdio; None at the end."""
    wake_r, wake_w = os.pipe()
    os.set_blocking(wake_w, False)
    signal.signal(signal.SIGCHLD, lambda *_: None)
    signal.set_wakeup_fd(wake_w)
    waiting = selectors.DefaultSelector()
    waiting.register(control, selectors.EVENT_READ)
    waiting.register(wake_r, selectors.EVENT_READ)
    running: dict[int, socket.socket] = {}
    while True:
        for key, _ in waiting.select():
            if key.fd == wake_r:
                os.read(wake_r, 4096)
                _reap(running)
                continue
            data, fds, _, _ = socket.recv_fds(control, 1, 4)
            if not data:
                return None
            reply = socket.socket(fileno=fds[0])
            job = _request(reply)
            pid = os.fork()
            if not pid:
                os.setpgid(0, 0)
                signal.set_wakeup_fd(-1)
                signal.signal(signal.SIGCHLD, signal.SIG_DFL)
                waiting.close()
                for sock in (control, reply, *running.values()):
                    sock.close()
                os.close(wake_r)
                os.close(wake_w)
                return job, fds[1:]
            for fd in fds[1:]:
                os.close(fd)
            running[pid] = reply
            _tell(reply, {"pid": pid})
            _reap(running)


def _request(reply: socket.socket) -> dict:
    return json.loads(b"".join(iter(lambda: reply.recv(65536), b"")))


def _reap(running: dict[int, socket.socket]) -> None:
    while running:
        pid, status = os.waitpid(-1, os.WNOHANG)
        if not pid:
            return
        if reply := running.pop(pid, None):
            _tell(reply, {"code": os.waitstatus_to_exitcode(status)})
            reply.close()


def _tell(reply: socket.socket, answer: dict) -> None:
    try:
        reply.sendall(json.dumps(answer).encode() + b"\n")
    except OSError:  # the caller is gone
        pass


def _become(job: dict, stdio: list[int]) -> None:
    """Make this forked child what a new interpreter started for ``job`` would be."""
    for target, fd in enumerate(stdio):
        os.dup2(fd, target)
    for fd in stdio:
        if fd > 2:
            os.close(fd)
    os.environ.clear()
    os.environ.update(job["env"])
    os.chdir(job["cwd"])
    os.umask(job["umask"])
    if tempfile := sys.modules.get("tempfile"):
        tempfile.tempdir = None  # cached from the server's environment
    unbuffered = bool(job["env"].get("PYTHONUNBUFFERED"))
    for name, fd, mode in (("stdin", 0, "r"), ("stdout", 1, "w"), ("stderr", 2, "w")):
        was = getattr(sys, name)
        raw = io.FileIO(fd, mode, closefd=False)
        if mode == "r":
            buffered = io.BufferedReader(raw)
        else:
            buffered = raw if unbuffered else io.BufferedWriter(raw)
        stream = io.TextIOWrapper(
            buffered,
            encoding=was.encoding,
            errors=was.errors,
            line_buffering=name == "stderr",
            write_through=unbuffered and mode == "w",
        )
        stream.mode = mode
        setattr(sys, name, stream)
        setattr(sys, f"__{name}__", stream)


#: The server's own ``__main__``, kept alive once a child's replaces it.
_kept: list = []


def _child(job: dict, stdio: list[int]) -> None:
    _become(job, stdio)
    args = job["args"]
    safe = bool(job["env"].get("PYTHONSAFEPATH"))
    # A module of its own, as a new interpreter's ``__main__`` is: the server's stays whole.
    main = types.ModuleType("__main__")
    _kept.append(sys.modules["__main__"])
    main.__dict__.update(__builtins__=__builtins__, __loader__=importlib.machinery.BuiltinImporter)
    if sys.version_info < (3, 14):  # 3.14 makes a module's annotations when first asked
        main.__dict__.update(__annotations__={})
    sys.modules["__main__"] = main
    if args[0] == "-c":
        if not safe:
            sys.path.insert(0, "")
        sys.argv = ["-c", *args[2:]]
        exec(compile(args[1], "<string>", "exec"), main.__dict__)
    else:
        import runpy

        if not safe:
            sys.path.insert(0, job["cwd"])
        sys.argv = ["-m", *args[2:]]
        runpy._run_module_as_main("ddflow")  # what `-m` itself calls


if __name__ == "__main__":
    del sys.path[0]  # this folder: a process of its own would not have it
    control = socket.socket(fileno=int(sys.argv[1]))
    import runpy  # noqa: F401  (loaded once, for every child)

    import ddflow.surfaces.cli
    import ddflow.surfaces.oneshot
    import ddflow.surfaces.startup  # noqa: F401  (all three, for every child)

    gc.collect()
    gc.freeze()  # no child collection writes to the shared pages
    if job := _serve(control):
        _child(*job)
