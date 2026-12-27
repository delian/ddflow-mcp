"""The answer of a command that met two versions of ddflow's own code (B4094c8040f).

ddflow often runs from a checkout that other lanes merge into. git writes a merge file by file, so a
command that starts meanwhile can load one module from before it and one from after, and stops where
the two do not fit. That is no fault of the command, and its exit must not read as a failed gate: it
says what happened and exits `NOTHING`, "could not run". The same error with nothing written lately
is a fault in the code and stays the traceback it was. Not seen here: two versions that do fit, and
the few modules python loads before `startup.main` runs (`surfaces/__init__.py` and its imports).

Ports and adapters: a surface module; the look at the files is `mcpshim.stale`'s. It is loaded only
after such an error, and imports little, since what it imports may be the module that is torn.
"""

from __future__ import annotations

import json
import re
import sys
import traceback
from pathlib import Path
from types import ModuleType

from ..mcpshim import stale

#: How python says that a function was called as another version of it wants to be.
_SIGNATURE = re.compile(r"[\w.<>]+\(\) (got (an unexpected|multiple values)|missing \d|takes )")
#: `core.outcome.NOTHING` and `FAIL`, not imported: see above.
_NOTHING, _FAIL = 2, 1


def _inside(filename: str | None) -> bool:
    return Path(filename or "").is_relative_to(stale.package_root())


def _ours(exc: BaseException) -> bool:
    """Did a module of this package lack something, not parse, or call what takes other arguments?"""
    if isinstance(exc, SyntaxError):
        return _inside(exc.filename)
    if isinstance(exc, TypeError):
        raised = traceback.extract_tb(exc.__traceback__)[-1:]
        return bool(_SIGNATURE.match(str(exc))) and any(_inside(f.filename) for f in raised)
    if isinstance(exc, ImportError):
        name = exc.name
    else:  # AttributeError: a module, or a class or object of one, lacks what the other version has
        obj = getattr(exc, "obj", None)
        name = obj.__name__ if isinstance(obj, ModuleType) else getattr(obj, "__module__", "")
    return str(name or "").split(".")[0] == __name__.split(".")[0]


def answer(exc: BaseException, typed: list[str], started_ns: int, begun: bool) -> int | None:
    """The exit code after saying so, or None when ``exc`` is not that. A hook keeps the exit it had:
    2 means "block" to a harness, and that is not decided here."""
    if not _ours(exc):
        return None
    root = stale.package_root()
    written = stale.written_since(root, started_ns)
    if not written:
        return None
    why = (
        f"ddflow's own code in {root} is being updated: {stale.describe(written)}, and this command "
        f"met two versions of it ({type(exc).__name__}: {exc}). Run it again in a few seconds"
        + ("; part of its work may be done, so look first." if begun else "; nothing was done.")
        + " If it still says this when nobody is writing there, the code is at fault."
    )
    sys.stderr.write(f"ddflow: {why}\n")
    code = _FAIL if typed[:1] == ["hooks"] else _NOTHING
    if "--json" in typed:
        name = "failed" if code == _FAIL else "nothing"
        body = {"refusal": {"reason": why, "outcome": name, "exit": code}}
        sys.stdout.write(json.dumps(body) + "\n")
    return code
