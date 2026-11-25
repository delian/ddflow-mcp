"""Run Hermes probes inside a disposable container, through an Exec port (HR-probes).

The operator consented (HR-decide, 2026-11-24) to installing Hermes 0.23.3 ONLY in a throwaway
container: no access to the home directory, keys, the ssh agent or the checkout; the one thing
mounted is a fresh empty probe directory. This module holds that contract as code:

* ``Exec`` is the port: ``run(argv, timeout, ...) -> ExecResult``. ``DockerExec`` is the adapter that
  reaches a container through ``docker``; ``FakeExec`` is the test double. The shared sandbox port
  (HR-sandbox-port) will replace DockerExec; the contract below does not change.
* ``container_argv`` builds the ``docker run`` command: one ``-v <probe dir>:/probe``, no env, no
  secret, capabilities dropped, no new privileges, bounded memory and processes.
* ``disposable`` always removes the container, also when a probe raises.
* ``save`` writes a dated, versioned fixture with every known secret value redacted.
"""

from __future__ import annotations

import contextlib
import json
import subprocess
import time
from collections.abc import Iterator, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Protocol

#: Output kept per stream in a fixture (a probe prints help pages, not logs).
MAX_FIXTURE_CHARS = 60_000


class Refused(Exception):
    """The probe directory or the request breaks the consent's scope."""


@dataclass
class ExecResult:
    argv: list[str]
    rc: int
    stdout: str
    stderr: str
    secs: float


class Exec(Protocol):
    def run(
        self, argv: Sequence[str], *, timeout: float, stdin: str | None = None
    ) -> ExecResult: ...


def exec_argv(container: str, argv: Sequence[str], env_names: Sequence[str] = ()) -> list[str]:
    """``docker exec`` for ``argv`` in ``container``. A secret reaches the process ONLY as an
    environment variable NAME (``-e NAME``): docker reads the value from the caller's environment,
    so no value is ever in an argv, a log or a fixture."""
    for n in env_names:
        if (
            not n.isidentifier()
        ):  # NAME=VALUE (or anything but a bare name) would put a value in an argv
            raise Refused("an env_names entry is not a bare environment variable name (not shown)")
    flags = [x for n in env_names for x in ("-e", n)]
    return ["docker", "exec", "-i", *flags, container, *argv]


class DockerExec:
    """The adapter: ``docker exec`` into a running probe container, or ``docker`` itself.
    ``env_names`` are the variable NAMES passed through to every exec (never values)."""

    def __init__(self, container: str = "", env_names: Sequence[str] = ()) -> None:
        self.container = container
        self.env_names = tuple(env_names)

    def run(self, argv: Sequence[str], *, timeout: float, stdin: str | None = None) -> ExecResult:
        full = list(argv)
        if self.container and full[:1] != ["docker"]:
            full = exec_argv(self.container, full, self.env_names)
        t0 = time.monotonic()
        try:
            p = subprocess.run(  # the adapter's one external call
                full, input=stdin, capture_output=True, text=True, timeout=timeout, check=False
            )
            return ExecResult(full, p.returncode, p.stdout, p.stderr, time.monotonic() - t0)
        except subprocess.TimeoutExpired as exc:
            out = (
                (exc.stdout or b"").decode()
                if isinstance(exc.stdout, bytes)
                else (exc.stdout or "")
            )
            return ExecResult(full, 124, out, f"timeout after {timeout}s", time.monotonic() - t0)


RATE_LIMITED = (
    "HTTP 429",
    "HTTP/1.1 429",
    "429 Too Many Requests",
    "RESOURCE_EXHAUSTED",
)  # wire words, not bare prose
#: A false positive only stops the batch early (safe, and the operator is told); a false negative would
#: spend quota on every remaining prompt, so the match errs towards stopping, and run_model_probes also
#: reads Hermes's own log, the authoritative signal.


def rate_limited(res: ExecResult) -> bool:
    """Did a run fail because the provider said 'slow down'? Only a failed run counts, and only the
    provider's own wording does (a bare "429" can be a model answer or a duration in milliseconds)."""
    text = f"{res.stdout}\n{res.stderr}"
    return res.rc != 0 and any(m.lower() in text.lower() for m in RATE_LIMITED)


def backoff_run(
    ex: Exec,
    argv: Sequence[str],
    *,
    timeout: float,
    budget_s: float = 1800.0,
    first_wait_s: float = 20.0,
    sleep=time.sleep,
    clock=time.monotonic,
) -> ExecResult:
    """Run ``argv``; on a rate-limit answer wait (doubling, capped at 300 s) and retry until the
    BUDGET is spent, then return the last result as it is. Another failure is never retried, and
    no other key or provider is ever tried."""
    t0, wait = clock(), first_wait_s
    while True:
        res = ex.run(argv, timeout=timeout)
        if not rate_limited(res) or clock() - t0 + wait > budget_s:
            return res
        sleep(wait)
        wait = min(wait * 2, 300.0)


class FakeExec:
    """Scripted results, in order; records every call. ``raise_on`` raises for that argv head."""

    def __init__(self, script: Sequence[ExecResult] = (), raise_on: str = "") -> None:
        self.script = list(script)
        self.raise_on = raise_on
        self.calls: list[list[str]] = []

    def run(self, argv: Sequence[str], *, timeout: float, stdin: str | None = None) -> ExecResult:
        self.calls.append(list(argv))
        if self.raise_on and argv and argv[0] == self.raise_on:
            raise RuntimeError(f"fake exec refused {argv[0]}")
        if self.script:
            return self.script.pop(0)
        return ExecResult(list(argv), 0, "", "", 0.0)


def check_probe_dir(path: Path) -> Path:
    """The probe directory must be fresh and empty (or not yet exist), and never a home
    directory, an ancestor of one, or part of the checkout."""
    p = Path(path).expanduser().resolve()
    home = Path.home().resolve()
    repo = Path(__file__).resolve().parents[2]
    if p == home or p in home.parents:
        raise Refused(f"{p} is the home directory or above it")
    if p == repo or (repo in p.parents and ".ddflow" not in p.parts):
        raise Refused(f"{p} is in the checkout")
    if p.exists() and any(p.iterdir()):
        raise Refused(f"{p} is not empty: the probe directory must be fresh")
    return p


def container_argv(name: str, probe_dir: Path, *, image: str) -> list[str]:
    """``docker run`` for a detached, resource-bounded probe container mounting ONLY the probe dir."""
    return [
        "docker", "run", "-d", "--name", name,
        "--cap-drop", "ALL", "--cap-add", "CHOWN", "--cap-add", "DAC_OVERRIDE",
        "--cap-add", "FOWNER", "--cap-add", "SETUID", "--cap-add", "SETGID",
        "--security-opt", "no-new-privileges",
        "--memory", "8g", "--pids-limit", "8192",
        "-v", f"{probe_dir}:/probe",
        "-w", "/probe", image, "sleep", "infinity",
    ]  # fmt: skip


@contextlib.contextmanager
def disposable(
    ex: Exec, probe_dir: Path, *, name: str, image: str = "ubuntu:22.04"
) -> Iterator[str]:
    """Start the probe container; ALWAYS remove it, also on an exception."""
    probe_dir = Path(probe_dir)
    probe_dir.mkdir(parents=True, exist_ok=True)
    ex.run(container_argv(name, probe_dir, image=image), timeout=300)
    try:
        yield name
    finally:
        ex.run(["docker", "rm", "-f", name], timeout=120)


def redact(text: str, secrets: Sequence[str]) -> str:
    for s in secrets:
        if s:
            text = text.replace(s, "[redacted]")
    return text


def save(
    dest: Path, name: str, res: ExecResult, *, version: str, date: str, secrets: Sequence[str] = ()
) -> Path:
    """Write one probe's result as a dated fixture (JSON): command, rc, bounded output, timing."""
    dest = Path(dest)
    dest.mkdir(parents=True, exist_ok=True)
    body = asdict(res)
    row = {
        "probe": name, "version": version, "date": date, "argv": [redact(a, secrets) for a in res.argv],
        "rc": res.rc, "secs": round(res.secs, 2),
        "stdout": redact(res.stdout, secrets)[:MAX_FIXTURE_CHARS],
        "stderr": redact(res.stderr, secrets)[:MAX_FIXTURE_CHARS],
        "truncated": len(body["stdout"]) > MAX_FIXTURE_CHARS or len(body["stderr"]) > MAX_FIXTURE_CHARS,
    }  # fmt: skip
    path = dest / f"{name}.json"
    path.write_text(json.dumps(row, indent=1) + "\n", encoding="utf-8")
    return path
