"""Where the suite's "person" tests end the walk up the process tree (Qd56fd8b120).

ddflow takes a marker-free process for an agent's when a PARENT process carries a marker. The suite
is usually run by an agent, so without a bound every test acting as the operator would be refused.
The bound is the pytest process itself, and only CODE sets it: an attribute of ``sys``, put into
each child interpreter by a ``sitecustomize`` written for this run. ddflow reads no environment
variable or file for it, so a shell cannot lower its own bound.
"""

from __future__ import annotations

import atexit
import os
import shutil
import sys
import tempfile
from pathlib import Path

ATTRIBUTE = "_ddflow_ancestry_top"
#: Where this run's ``sitecustomize`` lies; empty in a process that did not call `install`.
_where: list[str] = []


def pythonpath(*parts: str) -> str:
    """A child's ``PYTHONPATH`` of ``parts``, with the bound first: a helper that REPLACES the
    variable asks here, or its child walks on into the agent that runs the suite."""
    return os.pathsep.join(p for p in (*_where, *parts) if p)


def install() -> None:
    """Bound the walk at this process, for itself and for every Python child it starts."""
    pid = os.getpid()
    setattr(sys, ATTRIBUTE, pid)
    where = Path(tempfile.mkdtemp(prefix="ddflow-ancestry-"))
    (where / "sitecustomize.py").write_text(f"import sys\n\nsys.{ATTRIBUTE} = {pid}\n")
    _where[:] = [str(where)]
    os.environ["PYTHONPATH"] = pythonpath(os.environ.get("PYTHONPATH", ""))
    atexit.register(shutil.rmtree, where, True)
