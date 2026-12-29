"""ddflow's own code while a command replaces it (B-merge-of-ddflow-itself-skips-post-merge-check).

A process keeps the modules it has loaded and reads the others when it first needs them. A command
that lands a change in the checkout it runs from would then go on with old and new modules side by
side. `load_rest`, called right before the landing, makes it finish on the version it began with.

Ports and adapters: none needed. It imports this package's own modules, through the interpreter.
"""

from __future__ import annotations

import importlib
import pkgutil
import sys
from pathlib import Path

PACKAGE = __name__.partition(".")[0]
#: What loading a module of ours can end in: a file that is missing, broken or for another version, a
#: package it needs that is not installed, an entry point that exits.
UNLOADABLE = (
    ImportError, SyntaxError, NameError, AttributeError, TypeError, ValueError, LookupError,
    OSError, RuntimeError, SystemExit,
)  # fmt: skip


def _modules() -> list[str]:
    """Every module of the package but its entry points, which run when they are loaded."""
    package = sys.modules[PACKAGE]
    found = pkgutil.walk_packages(package.__path__, f"{PACKAGE}.", onerror=lambda _name: None)
    return [m.name for m in found if not m.name.endswith("__main__")]


def load_rest(repo: Path) -> int:
    """Load what is not loaded yet of the code this process runs, when that code lies in ``repo``;
    how many modules it loaded. One that cannot be loaded is left out: it could not be later."""
    where = Path(sys.modules[PACKAGE].__file__ or "").resolve()
    if not where.is_relative_to(Path(repo).resolve()):
        return 0
    loaded = 0
    for name in _modules():
        if name in sys.modules:
            continue
        try:
            importlib.import_module(name)
            loaded += 1
        except UNLOADABLE:  # a merge is not stopped by it
            continue
    return loaded
