"""Precompile a command gate's private bytecode cache (TS-gate-pycache).

A gate runs with an EMPTY `PYTHONPYCACHEPREFIX` and writes no bytecode, so that it can never
run a stale pyc somebody else wrote (B21). The price was that every process the command started
compiled every import again. So the modules of `[gates].pycache_warm` are compiled into that
private prefix before the command, with CHECKED_HASH pycs: hashed against the source on every
load, never stale. Whatever happens here, the gate's outcome is the command's.

Ports and adapters: this module is the service (policy: whether to warm, and the evidence).
Finding the interpreter and compiling are the `PyCompiler` port (`adapters.pycompile`, new:
filesystem and child process behind it); the clock is the `Clock` port; the environment is the
gate's own mapping, handed in.
"""

from __future__ import annotations

import shlex
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from ...adapters.clock import DEFAULT as CLOCK
from ...adapters.pycompile import DEFAULT, PyCompiler
from ...config import Config


def _runner(command: str, names: list[str]) -> tuple[list[str], str]:
    """The words of the first simple command that STARTS one of `names`, and that word (or ""):
    the head of a command (after any `VAR=`), the word after `-m`, or any word after `run`
    (`uv run --with x pytest`). `echo pytest` starts nothing; a runner started another way is
    only run without the warm-up."""
    lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    try:
        words = list(lexer)
    except ValueError:
        return [], ""
    segments: list[list[str]] = [[]]
    for word in words:
        if word and set(word) <= set("();<>|&"):
            segments.append([])
        else:
            segments[-1].append(word)
    for segment in segments:
        head, after_run, before = True, False, ""
        python = False
        for word in segment:
            python = python or (head and Path(word).name.startswith("python"))
            started = head or (after_run and before != "--with") or (python and before == "-m")
            if started and Path(word).name in names:
                return segment, word
            head = head and "=" in word
            after_run = after_run or word == "run"
            before = word
    return [], ""


def _optimization(words: list[str]) -> str:
    """ "1" or "2" for an -O or -OO given to a python the command names: the options right
    after it, before `-m`, a script or anything else."""
    options = False
    for word in words:
        if options and word in ("-O", "-OO"):
            return str(len(word) - 1)
        options = Path(word).name.startswith("python") or (
            options and word.startswith("-") and word not in ("-m", "-c")
        )
    return ""


def _warm_for_gate(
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
    python = compiler.interpreter(words, runner, cwd, env)
    if python is None:
        return {"pycache_warm": {"error": "no python interpreter found"}}
    if level := _optimization(words):  # an optimized interpreter reads other cache files
        env = {**env, "PYTHONOPTIMIZE": level}
    began = CLOCK.monotonic()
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
        "seconds": round(CLOCK.monotonic() - began, 1),
    }
    if got.missing:
        ev["missing"] = list(got.missing)
    if got.error:
        ev["error"] = got.error
    return {"pycache_warm": ev}
