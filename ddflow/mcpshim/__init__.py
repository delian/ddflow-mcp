"""The MCP shim and its probes. Stdlib only: this package is a security and stability surface."""

from .stale import own_scan, package_root

#: The shim's own code as this process found it, taken BEFORE the modules it runs are imported: a
#: change that lands while they are is then seen as one (at worst a restart that was not
#: needed), never missed. Only `stale` and `wire` are read earlier.
STARTED_ON = own_scan(package_root())
