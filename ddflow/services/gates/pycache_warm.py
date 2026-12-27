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
`_warm_for_ci_tree` (this layer, called by `services.ci.runner_stages`) adds no port: it reads
the ci gate's definition (`load_gates`), is handed the stage environment, and takes the folder
the run was started in as the base of a relative interpreter.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any

from ...adapters.clock import DEFAULT as CLOCK
from ...adapters.pycompile import DEFAULT, PyCompiler
from ...config import Config
from .defs import GateDef, load_gates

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
        "compiled": got.compiled,
        "failed": got.failed,
        "seconds": round(CLOCK.monotonic() - began, 1),
    }
    if got.missing:
        ev["missing"] = list(got.missing)
    if got.error:
        ev["error"] = got.error
    return {"pycache_warm": ev}


def _warm_for_ci_tree(
    cfg: Config,
    tree: Path,
    env: Mapping[str, str],
    command: str = "",
    compiler: PyCompiler = DEFAULT,
) -> dict[str, Any]:
    """`ddflow ci run`, started by the ci gate, tests `command` in a scratch `tree`: pycs are
    keyed by source path, so the gate's own warm-up is not found there. `gate.ci.pycache_python`
    is resolved from the folder the run was started in, the only one with its virtualenv yet.
    `{}` for a run no warming gate started: a cache prefix of the user's own is left alone."""
    prefix = env.get("PYTHONPYCACHEPREFIX", "")
    if env.get("DDFLOW_RUNNING_GATE") != "ci" or not Path(prefix).name.startswith(GATE_PREFIX):
        return {}
    gdef = load_gates(tree, cfg).get("ci")
    if gdef is None or not gdef.pycache_python:
        return {}
    python = gdef.pycache_python
    if Path(python).name != python:
        python = str(Path.cwd() / python)
    gdef = replace(gdef, pycache_python=python, command=command)
    return _warm_for_gate(cfg, gdef, tree, env, prefix, compiler)
