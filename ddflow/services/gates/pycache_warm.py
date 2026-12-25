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

import re
import shlex
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from ...adapters.clock import DEFAULT as CLOCK
from ...adapters.pycompile import DEFAULT, RUN_WRAPPERS, PyCompiler, python_word
from ...config import Config

#: What separates one simple command from the next.
_SEPARATORS = "();<>|&\n"


#: Options of a wrapper's `run` whose next word is their value. One that is not listed is
#: taken for a flag, so its value reads as the command and the gate only runs without the warm-up.
_VALUE_OPTIONS = ("--with", "--with-editable", "--python", "-p", "--from", "--group", "--extra")
_VALUE_OPTIONS += ("--directory", "--project", "--env-file", "--index-url")


def _command_at(segment: list[str], first: int) -> int:
    """Where the command a wrapper's `run` starts is: past its options and their values."""
    i = first + 2
    while i < len(segment) and segment[i].startswith("-"):
        i += 2 if segment[i] in _VALUE_OPTIONS else 1
    return i


def _runner(command: str, names: list[str]) -> tuple[list[str], str]:
    """The words of the first simple command that STARTS one of `names`, and that word (or ""):
    its command word (after any `VAR=`, or what a wrapper's `run` starts), or the module of
    that python's `-m`. `echo pytest` starts nothing; a runner started another way (add its
    wrapper to `[gates].pycache_warm_commands`) only runs without the warm-up."""
    # Not POSIX mode: a quoted `';'` keeps its quotes, so it is a word and no separator.
    lexer = shlex.shlex(command, posix=False, punctuation_chars=_SEPARATORS)
    lexer.whitespace_split = True
    lexer.whitespace = " \t\r"
    lexer.commenters = ""
    try:
        words = list(lexer)
    except ValueError:
        return [], ""
    segments: list[list[str]] = [[]]
    previous = ""  # the word as written: a quoted '\' is a literal, an unquoted one escapes
    for word in words:
        escaped, previous = previous == "\\", word  # `\;` is a word, not a command's end
        if word and not escaped and set(word) <= set(_SEPARATORS):
            segments.append([])
        elif len(word) > 1 and word[0] in "'\"" and word[-1] == word[0]:
            segments[-1].append(word[1:-1])
        else:
            segments[-1].append(word)
    for segment in segments:
        at = next((i for i, w in enumerate(segment) if "=" not in w), len(segment))
        if segment[at + 1 : at + 2] == ["run"] and Path(segment[at]).name in RUN_WRAPPERS:
            at = _command_at(segment, at)
        if at >= len(segment):
            continue
        if Path(segment[at]).name in names:
            return segment, segment[at]
        if Path(segment[at]).name.startswith("python"):
            module = _interpreter_options(segment[at + 1 :])[1]
            if module in names:
                return segment, module
    return [], ""


def _interpreter_options(words: list[str]) -> tuple[int, str]:
    """What CPython takes from the words after its name: how many `-O`, and the module of
    `-m` ("" when it runs a script, `-c` or nothing)."""
    level, skip = 0, False
    for i, word in enumerate(words):
        if skip:
            skip = False
        elif word == "-m":
            return level, "".join(words[i + 1 : i + 2])
        elif word in ("-W", "-X", "--check-hash-based-pycs"):
            skip = True
        elif word.startswith("-") and not word.startswith("--") and word != "-c":
            level += word.count("O") if word[1:].isalpha() else 0
        else:
            break
    return level, ""


def _optimization(words: list[str]) -> str:
    """ "1" or "2" for the `-O`s given to the python the command names, else ""."""
    at = python_word(words)
    head = next((i for i, w in enumerate(words) if "=" not in w), len(words))
    if at is None and words[head + 1 : head + 2] == ["run"]:  # past the wrapper's options
        here = _command_at(words, head)
        at = here if here < len(words) and Path(words[here]).name.startswith("python") else None
    level = _interpreter_options(words[at + 1 :])[0] if at is not None else 0
    return str(min(level, 2)) if level else ""


def _warm_for_gate(
    cfg: Config,
    command: str,
    cwd: Path,
    env: Mapping[str, str],
    prefix: str,
    compiler: PyCompiler = DEFAULT,
) -> dict[str, Any]:
    """Warm `prefix` for `command` and return the evidence, `{}` when there is nothing to gain:
    no modules or time configured, the gate set another prefix, no configured command in it, or it turns the hash check off."""
    g = cfg.gates
    if not g.pycache_warm or g.pycache_warm_timeout_s <= 0:
        return {}
    if env.get("PYTHONPYCACHEPREFIX") != prefix:
        return {}
    if re.search(r"check-hash-based-pycs\W+never", command):  # a stale pyc would run
        return {}
    words, runner = _runner(command, g.pycache_warm_commands)
    if not runner:
        return {}
    try:
        python = compiler.interpreter(words, runner, cwd, env)
    except OSError as exc:  # whatever goes wrong here, the command still runs
        return {"pycache_warm": {"error": str(exc)[:200]}}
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
