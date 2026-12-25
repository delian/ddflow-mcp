"""The `PyCompiler` port: precompile modules into ANOTHER interpreter's private bytecode cache.

The default adapter runs that interpreter once. It imports the named modules to learn what
they load, adds every file of a named package that lives under `cwd` (imports made later, inside
a command, are only there), and compiles each source with CHECKED_HASH, so a loaded pyc is
compared with a hash of its source and is never stale. Without a `PYTHONPYCACHEPREFIX` in `env`
it writes nothing: the caller's own `__pycache__` directories are never touched.
Stdlib only, no other ddflow layer.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol, runtime_checkable

from . import proc
from .ports import port


@dataclass(frozen=True)
class WarmResult:
    """`compiled` sources, `failed` to compile, `missing` modules (would not import), and
    `error` when the warm-up as a whole could not run or did not finish."""

    compiled: int = 0
    failed: int = 0
    missing: tuple[str, ...] = ()
    error: str = ""


@port
@runtime_checkable
class PyCompiler(Protocol):
    """Precompiling for a child interpreter. Home: `ddflow.adapters.pycompile`; fake `FakePyCompiler`."""

    def warm(
        self,
        python: str,
        *,
        cwd: Path,
        env: Mapping[str, str],
        modules: Sequence[str],
        timeout_s: float,
    ) -> WarmResult:
        """Compile what `modules` load into `env`'s PYTHONPYCACHEPREFIX. Never raises for the
        interpreter's own trouble: that is `error`."""


#: Marks the result line: a module imported by the child may print too.
_MARK = "@@ddflow-warm@@ "

# Runs in the TARGET interpreter (any 3.8+), so it is text and imports the standard library only.
# Test files are left to pytest, which writes its own rewritten pycs for them.
_CHILD = """
import fnmatch, importlib, json, os, py_compile, sys

def main(mark, modules):
    if not sys.pycache_prefix:
        print(mark + json.dumps({"error": "no private pycache prefix"}))
        return
    missing, trees = [], set()
    here = os.path.realpath(os.getcwd()) + os.sep
    for name in modules:
        try:
            importlib.import_module(name)
        except BaseException:
            missing.append(name)
            continue
        top = sys.modules.get(name.partition(".")[0])
        for d in getattr(top, "__path__", []):
            if os.path.realpath(d).startswith(here):
                trees.add(os.path.abspath(d))
    sources = {
        os.path.abspath(f)
        for m in list(sys.modules.values())
        if isinstance(f := getattr(m, "__file__", None), str) and f.endswith(".py")
    }
    for tree in trees:
        for d, _, files in os.walk(tree):
            sources.update(
                os.path.join(d, f)
                for f in files
                if f.endswith(".py") and f != "conftest.py"
                and not fnmatch.fnmatch(f, "test_*.py") and not fnmatch.fnmatch(f, "*_test.py")
            )
    compiled = failed = 0
    mode = py_compile.PycInvalidationMode.CHECKED_HASH
    for source in sorted(sources):
        try:
            py_compile.compile(source, doraise=True, invalidation_mode=mode)
            compiled += 1
        except Exception:
            failed += 1
    print(mark + json.dumps({"compiled": compiled, "failed": failed, "missing": missing}))

main(sys.argv[1], sys.argv[2:])
"""


class SystemPyCompiler:
    """The default adapter: one child of the target interpreter. Stateless."""

    def warm(
        self,
        python: str,
        *,
        cwd: Path,
        env: Mapping[str, str],
        modules: Sequence[str],
        timeout_s: float,
    ) -> WarmResult:
        got = proc.capture(
            [python, "-c", _CHILD, _MARK, *modules],
            timeout=timeout_s,
            cwd=cwd,
            env=dict(env),
            errors="replace",
        )
        if got.error is not None:
            return WarmResult(error=f"{type(got.error).__name__}: {got.error}"[:200])
        line = next((ln for ln in got.stdout.splitlines() if ln.startswith(_MARK)), "")
        if not line:
            tail = (got.stderr.strip().splitlines() or ["no output"])[-1]
            return WarmResult(error=f"exit {got.returncode}: {tail}"[:200])
        data = json.loads(line[len(_MARK) :])
        return WarmResult(
            compiled=data.get("compiled", 0),
            failed=data.get("failed", 0),
            missing=tuple(data.get("missing", ())),
            error=data.get("error", ""),
        )


#: The one stateless instance callers default to; a test passes `FakePyCompiler` instead.
DEFAULT = SystemPyCompiler()
