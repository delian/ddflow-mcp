"""Precompile a command gate's private bytecode cache (TS-gate-pycache).

A gate runs with an EMPTY `PYTHONPYCACHEPREFIX` and writes no bytecode, so that it can never
run a stale pyc somebody else wrote (B21). The price was that every process the command started
compiled every import again. So the modules of `[gates].pycache_warm` are compiled into that
private prefix before the command, with CHECKED_HASH pycs: hashed against the source on every
load, never stale. Whatever happens here, the gate's outcome is the command's.
"""

from __future__ import annotations

import os
import re
import shlex
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from ...adapters.env import PATH_SEP
from ...adapters.pycompile import DEFAULT, PyCompiler
from ...config import Config

_PYTHON = re.compile(r"python(\d+(\.\d+)?)?(\.exe)?$")


def _shebang(path: str) -> str | None:
    """The python a script names in its first line, or None."""
    try:
        with Path(path).open("rb") as fh:
            line = fh.readline(512)
    except OSError:
        return None
    if not line.startswith(b"#!"):
        return None
    for word in line[2:].decode("utf-8", "replace").split():
        if _PYTHON.match(Path(word).name):
            return word
    return None


def interpreter(words: list[str], runner: str, cwd: Path, env: Mapping[str, str]) -> str | None:
    """The interpreter the command will use: the python it names, else the tree's own
    virtualenv, else the python the runner's script names, else `python3` on PATH. A wrong
    guess costs the warm-up and changes nothing: each version has its own cache file names."""
    dirs = [d for d in env.get("PATH", "").split(PATH_SEP) if d]

    def found(word: str) -> str | None:
        """`word` as an executable file: itself (from `cwd`) when it is a path, else on PATH."""
        places = [cwd / word] if Path(word).name != word else [cwd / d / word for d in dirs]
        return next((str(p) for p in places if p.is_file() and os.access(p, os.X_OK)), None)

    for word in words:
        if _PYTHON.match(Path(word).name) and (python := found(word)):
            return python
    for venv in (cwd / ".venv" / "bin" / "python", cwd / ".venv" / "Scripts" / "python.exe"):
        if venv.is_file():
            return str(venv)
    script = found(runner)
    named = _shebang(script) if script else None
    return (found(named) if named else None) or found("python3")


def _runner(command: str, names: list[str]) -> tuple[list[str], str]:
    """The command's words and the first one that names a command of `names` (or "")."""
    try:
        words = shlex.split(command)
    except ValueError:
        return [], ""
    return words, next((w for w in words if Path(w).name in names), "")


def warm(
    cfg: Config,
    command: str,
    cwd: Path,
    env: Mapping[str, str],
    prefix: str,
    compiler: PyCompiler = DEFAULT,
) -> dict[str, Any]:
    """Warm `prefix` for `command` and return the evidence, `{}` when there is nothing to gain:
    no modules or time configured, the gate set another prefix, or no configured command in it."""
    g = cfg.gates
    if not g.pycache_warm or g.pycache_warm_timeout_s <= 0:
        return {}
    if env.get("PYTHONPYCACHEPREFIX") != prefix:
        return {}
    words, runner = _runner(command, g.pycache_warm_commands)
    if not runner:
        return {}
    python = interpreter(words, runner, cwd, env)
    if python is None:
        return {"pycache_warm": {"error": "no python interpreter found"}}
    began = time.monotonic()
    got = compiler.warm(
        python,
        cwd=cwd,
        env=env,
        modules=g.pycache_warm,
        timeout_s=g.pycache_warm_timeout_s,
    )
    ev: dict[str, Any] = {
        "compiled": got.compiled,
        "failed": got.failed,
        "seconds": round(time.monotonic() - began, 1),
    }
    if got.missing:
        ev["missing"] = list(got.missing)
    if got.error:
        ev["error"] = got.error
    return {"pycache_warm": ev}
