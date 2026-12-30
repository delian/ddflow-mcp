"""The `PyCompiler` port: precompile modules into ANOTHER interpreter's private bytecode cache.

The default adapter runs that interpreter once. A named module that lives under `cwd` is never
imported (and an installed module that tries to import one is refused): every source of its
package is read, and only what those import at module level from outside the tree is imported. Named installed modules are imported, to learn what they load. Each source found is
compiled with CHECKED_HASH, so a loaded pyc is
compared with a hash of its source and is never stale. Without a `PYTHONPYCACHEPREFIX` in `env`
it writes nothing: the caller's own `__pycache__` directories are never touched.
Installed modules that are imported run their top-level code here, before the gate's command.
`held` counts what a prefix has, by the Python that can read it.
Stdlib only, no other ddflow layer.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol, runtime_checkable

from . import proc
from .entropy import DEFAULT as ENTROPY
from .ports import port

#: The interpreter's tag in a pyc's name, between the module's and what may follow: pytest's mark
#: of a rewritten test, an optimization level.
_TAG = re.compile(r"\.([^.]+?)(?:-pytest-[\w.]+)?(?:\.opt-\w+)?\.pyc$")


@dataclass(frozen=True)
class WarmResult:
    """`compiled` sources, `failed` to compile, `missing` modules (would not import), `tag` of the
    interpreter it was for (`cpython-311`: no other version reads these files), and `error` when the warm-up as a whole could not run or did not finish."""

    compiled: int = 0
    failed: int = 0
    missing: tuple[str, ...] = ()
    error: str = ""
    tag: str = ""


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

    def held(self, prefix: Path) -> dict[str, int]:
        """How many compiled files ``prefix`` has for each interpreter tag; {} without any."""


# Runs in the TARGET interpreter (any 3.8+), so it is text and imports the standard library only.
# A module of the tree is never imported: importing it would run project code before the
# command, and its side effects could change what the command judges. It is read instead, and
# only what it imports from outside the tree is imported, to learn what that loads in turn.
# Test directories and conftest.py are left to pytest, which writes its own rewritten pycs.
_CHILD = """
import sys

sys.dont_write_bytecode = True  # this child writes only what it compiles, into the private prefix

# Its own helpers come from the interpreter's library only, never from the tree (`-c` puts the
# working folder first, and PYTHONPATH may name it); the path is put back right after.
_path = sys.path[:]
_lib = sys.modules["encodings"].__file__[: -len("encodings/__init__.py")]  # ends in a separator
sys.path[:] = [p for p in _path if (p + _lib[-1]).startswith(_lib) and "site-packages" not in p]
import ast, importlib, importlib.util, json, os, py_compile, site
sys.path[:] = _path

HERE = os.path.join(os.path.realpath(os.getcwd()), "")

def places(name):
    try:
        spec = importlib.util.find_spec(name)
    except BaseException:
        return None
    if spec is None:
        return None
    if spec.submodule_search_locations is not None:
        return list(spec.submodule_search_locations)
    return [spec.origin or ""]

def in_tree(path):
    if not os.path.isabs(path):  # "built-in", "frozen"
        return False
    prefix = os.path.realpath(sys.prefix) + os.sep

    def mine(full):
        # A virtualenv inside the tree is installed code; a prefix AROUND the tree (/usr) is not.
        installed = any(os.sep + d + os.sep in full for d in ("site-packages", "dist-packages")) or (
            prefix != HERE and prefix.startswith(HERE) and full.startswith(prefix)
        )
        return (full + os.sep).startswith(HERE) and not installed

    # A package linked into the tree is the project's code wherever its files are.
    return mine(os.path.abspath(path)) or mine(os.path.realpath(path))

class NoTree:
    "Refuses an import that resolves into the tree, whoever makes it."

    def find_spec(self, name, path=None, target=None):
        for finder in sys.meta_path:
            find = None if finder is self else getattr(finder, "find_spec", None)
            spec = find(name, path, target) if find else None
            if spec is not None:
                where = list(spec.submodule_search_locations or []) or [spec.origin or ""]
                if any(in_tree(p) for p in where):
                    raise ImportError("not imported while warming: " + name, name=name)
                return None
        return None

def tree_sources(where):
    if os.path.isfile(where):
        yield where
    for d, dirs, files in os.walk(where):
        dirs[:] = [n for n in dirs if n not in ("tests", "test", "__pycache__")]
        for f in files:
            if f.endswith(".py") and f != "conftest.py":
                yield os.path.join(d, f)

def imported_by(source):
    try:
        with open(source, "rb") as fh:
            tree = ast.parse(fh.read())
    except Exception:
        return
    # Module level only: an import inside a function is made when and if it runs, and
    # following those would load optional heavy libraries nobody asked for.
    nodes = [tree]
    while nodes:
        node = nodes.pop()
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            nodes.extend(ast.iter_child_nodes(node))
        if isinstance(node, ast.Import):
            for a in node.names:
                yield a.name
        elif isinstance(node, ast.ImportFrom) and not node.level and node.module:
            yield node.module
            for a in node.names:
                yield node.module + "." + a.name

def main():
    mark, modules = sys.argv[1], sys.argv[2:]
    del sys.argv[1:]  # no import may learn the mark and write the result for this child
    # Started with -S: site, and so any sitecustomize, runs here, behind the guard.
    first = NoTree()
    sys.meta_path.insert(0, first)
    try:
        site.main()
    except ImportError:
        pass
    sys.meta_path.remove(first)  # by identity: a .pth may have put its own finder before it
    if not sys.pycache_prefix:
        print(mark + json.dumps({"error": "no private pycache prefix"}))
        return
    missing, sources, seen, wanted = [], set(), set(), list(modules)
    local, guard = {}, NoTree()
    while wanted:
        name = wanted.pop()
        if name in seen or name == "*":
            continue
        seen.add(name)
        top = name.partition(".")[0]
        if top not in local:
            found = places(top)
            local[top] = None if found is None else [p for p in found if in_tree(p)]
            for where in local[top] or ():
                for source in tree_sources(os.path.abspath(where)):
                    sources.add(source)
                    wanted.extend(imported_by(source))
        if local[top] is None:
            if name in modules:
                missing.append(name)
        elif not local[top]:
            sys.meta_path.insert(0, guard)
            try:
                importlib.import_module(name)
            except BaseException:
                if name in modules:
                    missing.append(name)
            finally:
                sys.meta_path.remove(guard)
        elif name in modules and name != top:
            rest = name.split(".")[1:]
            if not any(
                os.path.isdir(os.path.join(w, *rest)) or os.path.isfile(os.path.join(w, *rest) + ".py")
                for w in local[top]
            ):
                missing.append(name)
    sources.update(
        os.path.abspath(f)
        for m in list(sys.modules.values())
        if isinstance(f := getattr(m, "__file__", None), str) and f.endswith(".py")
    )
    compiled = failed = 0
    mode = py_compile.PycInvalidationMode.CHECKED_HASH
    for source in sorted(sources):
        try:
            py_compile.compile(source, doraise=True, invalidation_mode=mode)
            compiled += 1
        except Exception:
            failed += 1
    print(mark + json.dumps({"compiled": compiled, "failed": failed, "missing": sorted(missing), "tag": sys.implementation.cache_tag}))
    # Leave at once: nothing an import registered for exit may run or print after the result.
    sys.stdout.flush()
    os._exit(0)

main()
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
        mark = f"@@ddflow-warm-{ENTROPY.token_hex()}@@ "
        got = proc.capture(
            [python, "-S", "-c", _CHILD, mark, *modules],
            timeout=timeout_s,
            cwd=cwd,
            env=dict(env),
            errors="replace",
        )
        if got.error is not None:
            return WarmResult(error=f"{type(got.error).__name__}: {got.error}"[:200])
        return _read_result(got.stdout, mark, got.returncode, got.stderr)

    def held(self, prefix: Path) -> dict[str, int]:
        # `m.cpython-311.pyc`, `m.cpython-311.opt-1.pyc`, or pytest's `m.cpython-311-pytest-9.2.pyc`
        tags = (_TAG.search(p.name) for p in prefix.rglob("*.pyc"))
        return dict(Counter(tag[1] for tag in tags if tag))


def _read_result(stdout: str, mark: str, returncode: int | None, stderr: str) -> WarmResult:
    """The child's result line. It leaves as soon as it has printed it, and what an import
    printed before, with or without a newline, is not it."""
    _, found, after = stdout.rpartition(mark)
    if not found:
        tail = (stderr.strip().splitlines() or ["no output"])[-1]
        return WarmResult(error=f"exit {returncode}: {tail}"[:200])
    result = after.partition("\n")[0]
    try:
        data = dict(json.loads(result))
        missing = data.get("missing", [])
        if not isinstance(missing, list):
            raise TypeError("missing is no list")
        return WarmResult(
            compiled=int(data.get("compiled", 0)),
            failed=int(data.get("failed", 0)),
            missing=tuple(str(m) for m in missing),
            error=str(data.get("error") or ""),
            tag=str(data.get("tag") or ""),
        )
    except (ValueError, TypeError, OverflowError):
        return WarmResult(error=f"unreadable result: {result.strip()}"[:200])


#: The one stateless instance callers default to; a test passes `FakePyCompiler` instead.
DEFAULT = SystemPyCompiler()
