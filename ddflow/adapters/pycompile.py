"""The `PyCompiler` port: precompile modules into ANOTHER interpreter's private bytecode cache.

The default adapter runs that interpreter once. A named module that lives under `cwd` is never
imported (and an installed module that tries to import one is refused): every source of its
package is read, and only what those import at module level from outside the tree is imported. Named installed modules are imported, to learn what they load. Each source found is
compiled with CHECKED_HASH, so a loaded pyc is
compared with a hash of its source and is never stale. Without a `PYTHONPYCACHEPREFIX` in `env`
it writes nothing: the caller's own `__pycache__` directories are never touched. It also says
which interpreter a command line will use, which is a matter of files on PATH and in the tree.
Stdlib only, no other ddflow layer.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol, runtime_checkable

from . import proc
from .env import PATH_SEP
from .ports import port


@dataclass(frozen=True)
class WarmResult:
    """`compiled` sources, `failed` to compile, `missing` modules (would not import), and
    `error` when the warm-up as a whole could not run or did not finish."""

    compiled: int = 0
    failed: int = 0
    missing: tuple[str, ...] = ()
    error: str = ""


_PYTHON = re.compile(r"python(\d+(\.\d+)?)?(\.exe)?$")


#: Wrappers whose `run` subcommand starts the command that follows.
RUN_WRAPPERS = ("uv", "poetry", "pdm", "hatch", "pipenv", "rye")


def python_word(words: Sequence[str]) -> int | None:
    """Where the command NAMES its python: its first word (after `VAR=`), or the word right
    after `<wrapper> run`. A python-looking argument anywhere else is somebody's argument."""
    first = next((i for i, w in enumerate(words) if "=" not in w), len(words))
    places = [first]
    if list(words[first + 1 : first + 2]) == ["run"] and Path(words[first]).name in RUN_WRAPPERS:
        places.append(first + 2)
    named = (i for i in places if i < len(words) and _PYTHON.match(Path(words[i]).name))
    return next(named, None)


@port
@runtime_checkable
class PyCompiler(Protocol):
    """Precompiling for a child interpreter. Home: `ddflow.adapters.pycompile`; fake `FakePyCompiler`."""

    def interpreter(
        self, words: Sequence[str], runner: str, cwd: Path, env: Mapping[str, str]
    ) -> str | None:
        """The interpreter a command (`words`, run from `cwd` with `env`) will use, where
        `runner` is its word that starts Python; None when none is found."""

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
    full = os.path.realpath(path)
    prefix = os.path.realpath(sys.prefix) + os.sep
    # A virtualenv inside the tree is installed code; a prefix AROUND the tree (/usr) is not.
    installed = any(os.sep + d + os.sep in full for d in ("site-packages", "dist-packages")) or (
        prefix != HERE and prefix.startswith(HERE) and full.startswith(prefix)
    )
    return (full + os.sep).startswith(HERE) and not installed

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

def main(mark, modules):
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
    print(mark + json.dumps({"compiled": compiled, "failed": failed, "missing": sorted(missing)}))
    # Leave at once: nothing an import registered for exit may run or print after the result.
    sys.stdout.flush()
    os._exit(0)

main(sys.argv[1], sys.argv[2:])
"""


def _is_file(path: Path) -> bool:
    """`Path.is_file`, False for a folder we may not look into (Python below 3.12 raises)."""
    try:
        return path.is_file()
    except OSError:
        return False


def _shebang(path: str) -> str | None:
    """The python a script names in its first line, or None."""
    try:
        with Path(path).open("rb") as fh:
            line = fh.readline(512)
    except OSError:
        return None
    if not line.startswith(b"#!"):
        return None
    words = line[2:].decode("utf-8", "replace").split()
    return next((w for w in words if _PYTHON.match(Path(w).name)), None)


class SystemPyCompiler:
    """The default adapter: one child of the target interpreter. Stateless."""

    def interpreter(
        self, words: Sequence[str], runner: str, cwd: Path, env: Mapping[str, str]
    ) -> str | None:
        """A wrapper's `run` gets the tree's virtualenv or nothing: which python the wrapper
        picks otherwise cannot be told from the command. Else the python the command names;
        else, when the command starts with the runner itself, the python its script names;
        else the tree's virtualenv, else `python3` on PATH. A wrong guess costs the warm-up
        and changes nothing: each version has its own cache file names."""
        dirs = [d for d in env.get("PATH", "").split(PATH_SEP) if d]

        def found(word: str) -> str | None:
            """`word` as an executable file: itself (from `cwd`) when a path, else on PATH."""
            places = [cwd / word] if Path(word).name != word else [cwd / d / word for d in dirs]
            return next((str(p) for p in places if _is_file(p) and os.access(p, os.X_OK)), None)

        venvs = (cwd / ".venv" / "bin" / "python", cwd / ".venv" / "Scripts" / "python.exe")
        venv = next((str(v) for v in venvs if _is_file(v)), None)
        head = next((i for i, w in enumerate(words) if "=" not in w), len(words))
        if list(words[head + 1 : head + 2]) == ["run"] and Path(words[head]).name in RUN_WRAPPERS:
            return venv
        at = python_word(words)
        if at is not None and (python := found(words[at])):
            return python
        script = found(runner)
        named = _shebang(script) if script else None
        if named and words[head : head + 1] == [runner] and (python := found(named)):
            return python
        return venv or found("python3")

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
            [python, "-S", "-c", _CHILD, _MARK, *modules],
            timeout=timeout_s,
            cwd=cwd,
            env=dict(env),
            errors="replace",
        )
        if got.error is not None:
            return WarmResult(error=f"{type(got.error).__name__}: {got.error}"[:200])
        # The child leaves as soon as it has printed its result, so the last mark is its own;
        # what an import printed before it, with or without a newline, is not.
        _, found, after = got.stdout.rpartition(_MARK)
        result = after.partition("\n")[0]
        if not found:
            tail = (got.stderr.strip().splitlines() or ["no output"])[-1]
            return WarmResult(error=f"exit {got.returncode}: {tail}"[:200])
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
            )
        except (ValueError, TypeError, OverflowError):
            return WarmResult(error=f"unreadable result: {result.strip()}"[:200])


#: The one stateless instance callers default to; a test passes `FakePyCompiler` instead.
DEFAULT = SystemPyCompiler()
