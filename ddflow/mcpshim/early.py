"""The state of the shim's files before anything else is imported (B2eea6e73b5).

The baseline of the shim's own code (`mcpshim.STARTED_ON`) is read by `stale`, whose imports take
tens of milliseconds. A file rewritten in that time would be read by the baseline as what this
process runs, although it had imported the one before. So this module, the first the package
imports and with nothing but `os`, notes what the files look like, and the package looks once more
after the baseline was taken.

What is left, about a millisecond: a change of `ddflow/__init__.py`, `mcpshim/__init__.py` or this
file after Python read it and before the line below ran. It is not noticed until the next change of
the shim's code. Only a program that starts the shim could see it, and that one's own file would
have the same gap. Stdlib only.
"""

from __future__ import annotations

import os


def files_now(package: str) -> dict[str, tuple[int, int, int]]:
    """(mtime, size, ctime) of the shim's python files: `package` is its directory, and the
    `__init__.py` one level up is the one other file it runs."""
    found = {}
    for top in (package, f"{package}/.."):
        with os.scandir(top) as entries:
            for e in entries:
                if e.name == "__init__.py" or (top == package and e.name.endswith(".py")):
                    st = e.stat()
                    found[f"{top}/{e.name}"] = (st.st_mtime_ns, st.st_size, st.st_ctime_ns)
    return found


def before(package: str) -> dict[str, tuple[int, int, int]]:
    """`files_now`, or nothing when it cannot be told: then the baseline stands alone."""
    try:
        return files_now(package)
    except OSError:
        return {}


#: One spelling for both looks: two would differ for ever, and `auto` would restart for ever.
PACKAGE = __file__.rpartition("early.py")[0].rstrip("/\\")
BEFORE = before(PACKAGE)
