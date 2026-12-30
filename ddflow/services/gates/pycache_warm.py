"""Precompile a command gate's private bytecode cache (TS-gate-pycache).

A gate runs with an EMPTY `PYTHONPYCACHEPREFIX` and writes no bytecode, so that it can never
run a stale pyc somebody else wrote (B21). The price was that every process the command started
compiled every import again. A gate that names its interpreter (`gate.<id>.pycache_python`)
gets the modules of `[gates].pycache_warm` compiled into that private prefix first, with
CHECKED_HASH pycs: hashed against the source on every load, never stale. Nothing is guessed from
the command line. Whatever happens here, the gate's outcome is the command's.

Ports and adapters: this module is the service (policy: whether to warm, and the evidence).
Compiling is the `PyCompiler` port (`adapters.pycompile`, new: child process and files behind
it); the clock is the `Clock` port; the environment is the gate's own mapping, handed in.
A ci run (`services.ci.runner_stages`) tests in a scratch tree, whose Python is known only once its
tests run: they fill the private cache themselves (`_filled_by_the_tests`), and the run record says
for which Python versions it held files (`_ci_cache_held`, by `PyCompiler.held`; no new port).
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from ...adapters.clock import DEFAULT as CLOCK
from ...adapters.pycompile import DEFAULT, PyCompiler
from ...config import Config
from .defs import GateDef

#: How the folder a gate makes for its private prefix is named (`gates.runner`).
GATE_PREFIX = "ddflow-pyc-"

_SHELL_QUOTING = str.maketrans("", "", "'\"\\")


def _warm_for_gate(
    cfg: Config,
    gdef: GateDef,
    cwd: Path,
    env: Mapping[str, str],
    prefix: str,
    compiler: PyCompiler = DEFAULT,
) -> dict[str, Any]:
    """Warm `prefix` with `python` and return the evidence; `{}` when the gate asks for none: no
    interpreter named, no modules or time configured, or the gate set another prefix."""
    g = cfg.gates
    python = gdef.pycache_python
    if not python or not g.pycache_warm or g.pycache_warm_timeout_s <= 0:
        return {}
    if env.get("PYTHONPYCACHEPREFIX") != prefix:
        return {}
    # `--check-hash-based-pycs never` would run a stale pyc; the value is not read, and the
    # quotes and backslashes a shell removes from a word are removed first.
    if "check-hash-based-pycs" in gdef.command.translate(_SHELL_QUOTING):
        return {"pycache_warm": {"skipped": "the command sets how pycs are checked"}}
    began = CLOCK.monotonic()
    got = compiler.warm(
        python,
        cwd=cwd,
        env=env,
        modules=g.pycache_warm,
        timeout_s=g.pycache_warm_timeout_s,
    )
    ev: dict[str, Any] = {
        "python": got.tag,
        "compiled": got.compiled,
        "failed": got.failed,
        "seconds": round(CLOCK.monotonic() - began, 1),
    }
    if got.missing:
        ev["missing"] = list(got.missing)
    if got.error:
        ev["error"] = got.error
    return {"pycache_warm": ev}


def _is_ci_gates_own(env: Mapping[str, str]) -> bool:
    """Whether ``env`` is of a run the ci gate started, with the private cache that gate made. A
    cache prefix of the user's own is left alone."""
    name = Path(env.get("PYTHONPYCACHEPREFIX", "")).name
    return env.get("DDFLOW_RUNNING_GATE") == "ci" and name.startswith(GATE_PREFIX)


def _filled_by_the_tests(env: Mapping[str, str]) -> dict[str, str]:
    """``env`` for a stage of a ci run: its processes write what they compile into the ci gate's
    private cache. The cache is new with the run, so nobody else's stale file can be in it, and
    whatever Python the tests use, the processes after the first find what they need
    (B-ci-pycache-warmed-for-another-python). A warm-up could only guess that Python: the scratch
    tree's virtualenv is often made by the run itself; measured, it would save nothing more."""
    own = _is_ci_gates_own(env)
    return {k: v for k, v in env.items() if not (own and k == "PYTHONDONTWRITEBYTECODE")}


def _ci_cache_held(
    env: Mapping[str, str], compiler: PyCompiler | None = None
) -> dict[str, int] | None:
    """How many files the ci gate's private cache holds after a run for each Python version; None
    for a run that has no such cache."""
    if not _is_ci_gates_own(env):
        return None
    return (compiler or DEFAULT).held(Path(env["PYTHONPYCACHEPREFIX"]))
