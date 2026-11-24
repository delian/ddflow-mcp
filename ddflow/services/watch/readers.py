"""The sources a watch reads, behind injectable ports (P-schedule.watch).

`http` goes through the `HttpClient` port (its fake `FakeHttpClient`), `command` through an argv runner
and `file` through a file reader: `Ports` holds the three, a test swaps them. Each reader answers with a
`Read`: the text, or why there is none -- UNAVAILABLE, never an empty text read as 'unchanged'. The
network and the commands are operator-defined: a host or a program not in `[watch].allowed_hosts` /
`allowed_commands` is not touched, whatever a committed definition says.
"""

from __future__ import annotations

import subprocess
import urllib.parse
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from ...adapters import http as HTTP
from ...adapters import proc as PROC
from ...adapters.registry import Registry
from ...config import Config
from ...core.watch import Watch


@dataclass(frozen=True)
class Read:
    """A source's text, or None and the reason it could not be read."""

    text: str | None
    reason: str = ""


def _run_argv(argv: list[str], timeout_s: float) -> tuple[int | None, str, str]:
    """``(exit code or None, stdout, why not)``: the default argv runner (no shell, stdin detached)."""
    try:
        done = PROC.run(argv, capture_output=True, text=True, timeout=timeout_s, check=False)
    except subprocess.TimeoutExpired:
        return None, "", f"timed out after {timeout_s:g}s"
    except OSError as exc:
        return None, "", f"could not run {argv[0]}: {exc}"
    return done.returncode, done.stdout, done.stderr.strip()[:200]


def _read_file(path: Path, max_bytes: int) -> str | None:
    """The file's text up to ``max_bytes``, or None when it cannot be read."""
    try:
        with path.open("rb") as fh:
            return fh.read(max_bytes).decode("utf-8", errors="replace")
    except OSError:
        return None


@dataclass
class Ports:
    http: HTTP.HttpClient = field(default_factory=HTTP.default_client)
    run_argv: Callable[[list[str], float], tuple[int | None, str, str]] = _run_argv
    read_file: Callable[[Path, int], str | None] = _read_file


#: The ports in force; a test replaces this object's fields (or the object) with fakes.
PORTS = Ports()

Reader = Callable[[Watch, Config, Path, Ports], Read]
#: Source readers by kind: a new kind is a new registration.
READERS: Registry[Reader] = Registry("watch source")


def read_http(w: Watch, cfg: Config, repo: Path, ports: Ports) -> Read:
    url = w.source["url"]
    host = urllib.parse.urlsplit(url).hostname or ""
    if host not in cfg.watch.allowed_hosts:
        return Read(
            None, f"host {host or url!r} is not in [watch].allowed_hosts (an operator allows it)"
        )
    try:
        got = ports.http.request(
            "GET",
            url,
            headers={"Accept": "application/json, text/plain, */*"},
            timeout=float(cfg.watch.timeout_s),
            max_bytes=int(cfg.watch.max_bytes),
        )
    except HTTP.HttpError as exc:
        return Read(None, f"{exc.kind}: {exc}")
    return Read(got.body.decode("utf-8", errors="replace"))


def read_command(w: Watch, cfg: Config, repo: Path, ports: Ports) -> Read:
    argv = w.source["argv"]
    prog = argv[0]
    if "/" in prog or prog not in cfg.watch.allowed_commands:
        return Read(
            None, f"program {prog!r} is not in [watch].allowed_commands (an operator allows it)"
        )
    code, out, why = ports.run_argv(list(argv), float(cfg.watch.timeout_s))
    if code is None:
        return Read(None, why)
    if code != 0:
        return Read(None, f"{prog} exited {code}" + (f": {why}" if why else ""))
    return Read(out[: int(cfg.watch.max_bytes)])


def read_file(w: Watch, cfg: Config, repo: Path, ports: Ports) -> Read:
    rel = Path(w.source["path"])
    if rel.is_absolute() or ".." in rel.parts:
        return Read(None, f"path {rel} must stay inside the project")
    text = ports.read_file(Path(repo) / rel, int(cfg.watch.max_bytes))
    return Read(text) if text is not None else Read(None, f"cannot read {rel}")


READERS.register(read_http, "http")
READERS.register(read_command, "command")
READERS.register(read_file, "file")
