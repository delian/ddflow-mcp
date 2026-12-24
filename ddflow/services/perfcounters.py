"""What one command costs in counted work: log reads, folds, plans, processes, imports.

Seconds vary 2-4x on a shared host; these counts do not, and they do not depend on the size
of the log either (r-perf-budget: counters gate hard, wall time is informational). `measure`
runs one command line in a fresh interpreter, as `python -m MODULE` does, and returns its
counters. tests/perf/test_verb_counters.py holds them to a baseline.

A counter whose function the command never called reads `NOT_EXERCISED`, never 0, and a
command that did not exit as expected is an error, so one that failed early cannot look cheap.

Ports and adapters: the environment is read through the `Env` port (a parameter), the child
process starts through `ddflow.adapters.proc`; no new port.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

from ..adapters import env as environment
from ..adapters import proc
from . import perfcounters_child as child

NOT_EXERCISED = child.NOT_EXERCISED
#: Every counter `measure` returns, beside `exit`.
COUNTERS = (*(c for c, _m, _n in child.WRAPPED), *child.WATCHED)

#: What the fresh interpreter runs: the child half by its path, so that nothing of ddflow is
#: imported before the command does it.
_BOOT = (
    "import importlib.util as u, sys; s = u.spec_from_file_location('_counters', sys.argv[1]);"
    " m = u.module_from_spec(s); s.loader.exec_module(m); m.main(*sys.argv[2:])"
)


def _environment(env: environment.Env, home: Path, agent: str) -> dict[str, str]:
    """A bare environment: a harness's variables name the caller, and an unnamed caller is
    what must be measured when ``agent`` is empty."""
    out = {k: v for k in ("PATH", "LANG", "SYSTEMROOT") if (v := env.get(k)) is not None}
    out.update(HOME=str(home), PYTHONPATH=str(Path(__file__).resolve().parents[2]))
    out["PYTHONHASHSEED"] = "0"
    if agent:
        out["DDFLOW_AGENT"] = agent
    return out


def _counters(output: str) -> dict[str, Any]:
    """The counters on the last marked line of the child's output; {} when it wrote none."""
    _before, mark, line = output.rpartition(f"\n{child.MARK}")
    return json.loads(line.splitlines()[0]) if mark else {}


def measure(
    repo: Path,
    argv: list[str],
    *,
    home: Path,
    timeout_s: float,
    agent: str = "",
    stdin: str = "",
    expect: int = 0,
    module: str = "ddflow",
    env: environment.Env = environment.DEFAULT,
) -> dict[str, Any]:
    """The counters of one command line run on the project at ``repo``: `COUNTERS` and `exit`.
    ``module`` is what runs, as `python -m` would: the `ddflow` command, or a server fed by ``stdin``.

    The command runs for real, so a write verb writes: hand it a throwaway project. ``home`` is
    the child's home directory. Raises `RuntimeError`, with the command's own output, when it
    did not exit with ``expect``: a command that failed was not measured."""
    ran = proc.run(
        [sys.executable, "-c", _BOOT, child.__file__, module, *argv],
        cwd=str(repo), env=_environment(env, home, agent), capture_output=True, text=True,
        input=stdin, timeout=timeout_s, check=False,
    )  # fmt: skip
    got = _counters(ran.stdout)
    if got.get("exit") != expect:
        raise RuntimeError(
            f"{' '.join(argv)}: {NOT_EXERCISED}, exit {got.get('exit', ran.returncode)}, "
            f"expected {expect}: {(ran.stderr or ran.stdout)[-600:]}"
        )
    return got
