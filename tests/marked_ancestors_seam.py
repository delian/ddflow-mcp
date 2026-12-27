"""Where the suite's "person" tests end the walk up the process tree (Qd56fd8b120).

ddflow takes a marker-free process for an agent's when a PARENT process carries a marker. The suite
is usually run by an agent, so without a bound every test acting as the operator would be refused.
ddflow itself has NO bound to set. The TEST side puts one there: a ``sitecustomize`` written for
this run replaces the walk function, in each child interpreter, with one that ends at the pytest
process. That is patching ddflow's code from outside, which needs code injected into its
interpreter; no variable, file or attribute that ddflow reads does it.
"""

from __future__ import annotations

import atexit
import os
import shutil
import tempfile
from pathlib import Path

#: Where this run's ``sitecustomize`` lies; empty in a process that did not call `install`.
_where: list[str] = []

#: Run in every child at start: patch `ddflow.adapters.proc.marked_ancestor` when it is imported.
_PATCH = """\
import sys
from importlib.abc import MetaPathFinder
from importlib.util import find_spec

_BOUND = {bound}
_TARGET = "ddflow.adapters.proc"


def _bound(module):
    import os
    from pathlib import Path

    real = module.marked_ancestor

    def marked_ancestor(pid, names, *, top=0, procfs=Path("/proc")):
        if not top and procfs == Path("/proc"):  # a test's own procfs is walked whole
            if os.getpid() == _BOUND:
                return None
            top = _BOUND
        return real(pid, names, top=top, procfs=procfs)

    module.marked_ancestor = marked_ancestor


class _Bounded(MetaPathFinder):
    def find_spec(self, name, path=None, target=None):
        if name != _TARGET:
            return None
        sys.meta_path.remove(self)
        spec = find_spec(name)
        run = spec.loader.exec_module
        spec.loader.exec_module = lambda module: (run(module), _bound(module))
        return spec


if _TARGET in sys.modules:
    _bound(sys.modules[_TARGET])
else:
    sys.meta_path.insert(0, _Bounded())
"""


def pythonpath(*parts: str) -> str:
    """A child's ``PYTHONPATH`` of ``parts``, with the bound first: a helper that REPLACES the
    variable asks here, or its child walks on into the agent that runs the suite."""
    return os.pathsep.join(p for p in (*_where, *parts) if p)


def install() -> None:
    """Bound the walk at this process, for itself and for every Python child it starts."""
    code = _PATCH.format(bound=os.getpid())
    where = Path(tempfile.mkdtemp(prefix="ddflow-ancestry-"))
    (where / "sitecustomize.py").write_text(code)
    exec(compile(code, str(where / "sitecustomize.py"), "exec"), {})  # this process too
    _where[:] = [str(where)]
    os.environ["PYTHONPATH"] = pythonpath(os.environ.get("PYTHONPATH", ""))
    atexit.register(shutil.rmtree, where, True)
