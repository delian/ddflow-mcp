"""The MCP shim and its probes. Stdlib only: this package is a security and stability surface."""

from .early import BEFORE, PACKAGE, before  # first: it notes the files before the rest is imported
from .stale import own_scan, package_root

#: The shim's own code as this process found it, taken before the modules it runs are imported: a
#: change that lands meanwhile is then seen as one (at worst a restart that was not needed; `early` says
#: what about a millisecond still leaves open). Only `early`, `stale` and `wire` are read before; `BEFORE` covers a change of theirs.
STARTED_ON = own_scan(package_root())
if BEFORE and before(PACKAGE) != BEFORE:
    STARTED_ON["(changed while it was imported)"] = (-1, 0)
