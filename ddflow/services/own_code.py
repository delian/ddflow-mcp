"""ddflow's own code while a command replaces it (B-merge-of-ddflow-itself-skips-post-merge-check).

A process keeps the modules it has loaded and reads the others when it first needs them. A command
that lands a change in the checkout it runs from would then go on with old and new modules side by
side. `load_rest`, called when that command starts, makes it finish on the version it began with.

Not under the merge lock (operator, Q6341f2e1e0): a merge that waits for the lock usually waits for
another one to finish, and would then load the files that one has just replaced. Loaded at the start,
nothing that lands later is taken in. Another merge that lands while the command itself starts, its
first second or so, can still split it, as it can any ddflow command: known, and left so.

Ports and adapters: no new port. It loads this package's own modules, through the interpreter, and
asks git through `infra.worktree` whether the checkout holds them.
"""

from __future__ import annotations

import importlib
import sys
from collections.abc import Callable
from contextlib import suppress
from importlib.abc import MetaPathFinder
from pathlib import Path
from typing import Any

from ..infra import worktree as W

PACKAGE = __name__.partition(".")[0]


def _modules() -> list[str]:
    """Every module of the package but its entry points, by its file: no code runs to find them."""
    top = Path(sys.modules[PACKAGE].__file__ or "").parent
    found = []
    for path in sorted(top.rglob("*.py")):
        parts = path.relative_to(top).with_suffix("").parts
        folders = [top.joinpath(*parts[:n]) for n in range(1, len(parts))]
        if parts[-1] == "__main__" or not all((f / "__init__.py").is_file() for f in folders):
            continue  # it runs when it is loaded; or a file of a folder that is no package
        if name := ".".join(parts[:-1] if parts[-1] == "__init__" else parts):
            found.append(f"{PACKAGE}.{name}")
    return found


def _silent(_line: str) -> None:
    return None


class _Closed(MetaPathFinder):
    """Refuses to load any module of the package from its files. One that is loaded is not asked for
    here, and other packages, and entry points (a program of its own), are not ours to refuse."""

    def find_spec(self, fullname: str, path: Any = None, target: Any = None) -> None:
        ours = fullname.startswith(f"{PACKAGE}.") and not fullname.endswith("__main__")
        if ours and fullname not in sys.modules:
            raise ModuleNotFoundError(
                f"{fullname} was not loaded before a merge that may have replaced it", name=fullname
            )


def _replaces_this_code(repo: Path) -> bool:
    """Does ``repo``'s own history hold the code this process runs? A virtual environment or a linked
    worktree in the project only lies there: git does not track it."""
    code = Path(sys.modules[PACKAGE].__file__ or "").resolve()
    repo = Path(repo).resolve()
    if not code.is_relative_to(repo):
        return False
    told = W.git(repo, "ls-files", "--", str(code.relative_to(repo)))
    return bool(told.out.strip()) or not told.ok  # git that cannot say is no "it does not"


def load_rest(repo: Path, say: Callable[[str], None] | None = None) -> list[str]:
    """Load what is not loaded yet of the code this process runs, when a landing in ``repo`` may
    replace it, and load nothing of it from then on: a file the landing repairs or adds is of the
    other version. The landing goes on, for it may BE the repair; the modules that could not be
    loaded are named to ``say`` and returned."""
    if not _replaces_this_code(repo):
        return []
    out = []
    for name in _modules():
        if sys.modules.get(name) is not None:
            continue
        sys.modules.pop(name, None)  # None: an import of it was interrupted, which says nothing
        with suppress(Exception, SystemExit):  # however it is broken: the landing may repair it
            importlib.import_module(name)
        if name not in sys.modules:
            out.append(name)
            (say or _silent)(
                f"NOTE: {name} could not be loaded before the landing and is left out: what follows "
                "the merge may end early. Run it again then"
            )
    if not any(isinstance(finder, _Closed) for finder in sys.meta_path):
        sys.meta_path.insert(0, _Closed())
    return out
