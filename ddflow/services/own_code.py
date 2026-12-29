"""ddflow's own code while a command replaces it (B-merge-of-ddflow-itself-skips-post-merge-check).

A process keeps the modules it has loaded and reads the others when it first needs them. A command
that lands a change in the checkout it runs from would then go on with old and new modules side by
side. `load_rest`, called right before the landing, makes it finish on the version it began with.

Ports and adapters: none needed. It imports this package's own modules, through the interpreter.
"""

from __future__ import annotations

import importlib
import sys
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path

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


def load_rest(repo: Path, say: Callable[[str], None] | None = None) -> list[str]:
    """Load what is not loaded yet of the code this process runs, when that code lies in ``repo``.
    A module that cannot be loaded stays out for good: the landing may repair its file, and that
    would be the other version. The landing goes on, for it may BE the repair; such modules are
    named to ``say`` and returned."""
    where = Path(sys.modules[PACKAGE].__file__ or "").resolve()
    if not where.is_relative_to(Path(repo).resolve()):
        return []
    out = []
    for name in _modules():
        if name in sys.modules:
            continue
        with suppress(Exception, SystemExit):  # however it is broken: the landing may repair it
            importlib.import_module(name)
        if name not in sys.modules:
            sys.modules[name] = None  # type: ignore[assignment]  # an import of it fails from now on
            out.append(name)
            (say or _silent)(
                f"NOTE: {name} could not be loaded before the landing and is left out: what follows "
                "the merge may end early. Run it again then"
            )
    return out
