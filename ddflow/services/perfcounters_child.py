"""The measured half of `perfcounters`: counts what one command does, inside its own process.

Standard library only, and loaded by its path, never as `ddflow.services.perfcounters_child`:
importing the package first would hide what the command itself imports, and a name another
module bound with `from x import f` before the wrap would escape the count. So each counted
function is wrapped at the moment the command imports the module that defines it, and its
counter is a number only once it was called: never 0 for a path that did not run.

Ports and adapters: none can be used here (importing one is importing ddflow); the module
does no IO of its own but writing the counters to its standard output.
"""

from __future__ import annotations

import functools
import gc
import importlib
import importlib.abc
import importlib.util
import json
import runpy
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

NOT_EXERCISED = "not exercised"
#: Starts the last line of the child's output, the one that carries the counters.
MARK = "ddflow-counters "

#: (counter, module that defines the function, dotted name in it).
WRAPPED: tuple[tuple[str, str, str], ...] = (
    ("reads", "ddflow.infra.log._read", "_ReadMixin._read_all_uncached"),
    ("folds", "ddflow.core.model", "fold"),
    ("plans", "ddflow.core.schedule", "plan"),
    ("shard_lists", "ddflow.infra.log._eventlog", "EventLog.shards"),
    ("appends", "ddflow.infra.log._eventlog", "EventLog._write"),
    ("event_locks", "ddflow.infra.log._eventlog", "_flock"),
)
#: (module, function) by which a command ends its process without the interpreter's shutdown: the
#: counters are written before it, for nothing runs after it.
LEAVES = ("ddflow.adapters.proc", "hard_exit")
#: Counted by the interpreter itself, so always exercised.
WATCHED = ("shard_opens", "processes", "modules", "collections")


class Meter:
    """The counts of this process, and the import hook that wraps the counted functions."""

    def __init__(self) -> None:
        self.counts: dict[str, Any] = dict.fromkeys((c for c, _m, _n in WRAPPED), NOT_EXERCISED)
        self.counts.update(dict.fromkeys(WATCHED, 0))

    def start(self) -> None:
        sys.meta_path.insert(0, _Wrapper(self))
        sys.addaudithook(self._audit)
        gc.callbacks.append(self._collected)

    def _audit(self, event: str, args: tuple) -> None:
        if event == "subprocess.Popen":
            self.counts["processes"] += 1
        elif event == "open" and isinstance(args[0], (str, Path)):
            path = "/" + str(args[0]).replace("\\", "/")
            if path.endswith(".jsonl") and "/.ddflow/events/" in path:
                self.counts["shard_opens"] += 1

    def _collected(self, phase: str, _info: dict) -> None:
        self.counts["collections"] += phase == "start"

    def wrap(self, module: Any) -> None:
        """Count the calls of the functions `WRAPPED` names in ``module``, just imported."""
        for counter, name, dotted in WRAPPED:
            if name != module.__name__:
                continue
            *owners, attr = dotted.split(".")
            owner = functools.reduce(getattr, owners, module)
            setattr(owner, attr, self._counted(counter, getattr(owner, attr)))
        if module.__name__ == LEAVES[0]:
            setattr(module, LEAVES[1], self._leaving(getattr(module, LEAVES[1])))

    def _leaving(self, leave: Callable) -> Callable:
        @functools.wraps(leave)
        def left(code: int) -> None:
            try:
                self.write(code)
            finally:  # the counts are best effort (a closed pipe), the exit is not
                leave(code)

        return left

    def write(self, code: Any) -> None:
        """The counters and the exit code, as the last line of output."""
        sys.stdout.write(f"\n{MARK}{json.dumps({'exit': code or 0, **self.report()})}\n")
        sys.stdout.flush()

    def _counted(self, counter: str, fn: Callable) -> Callable:
        @functools.wraps(fn)
        def counted(*args: Any, **kwargs: Any) -> Any:
            before = self.counts[counter]
            self.counts[counter] = 1 if before == NOT_EXERCISED else before + 1
            return fn(*args, **kwargs)

        return counted

    def report(self) -> dict[str, Any]:
        loaded = [m for m in sys.modules if m == "ddflow" or m.startswith("ddflow.")]
        return {**self.counts, "modules": len(loaded)}


class _Wrapper(importlib.abc.MetaPathFinder):
    """Runs `Meter.wrap` right after a counted module's own code, before its importer binds
    any name from it."""

    def __init__(self, meter: Meter) -> None:
        self.meter = meter
        self.names = {LEAVES[0], *(m for _c, m, _n in WRAPPED)}

    def find_spec(self, fullname: str, path: Any, target: Any = None) -> Any:
        if fullname not in self.names:
            return None
        self.names.discard(fullname)  # the lookup below must reach the ordinary finders
        spec = importlib.util.find_spec(fullname)
        if spec is None or spec.loader is None:
            return None
        run = spec.loader.exec_module

        def exec_module(module: Any) -> None:
            run(module)
            self.meter.wrap(module)

        spec.loader.exec_module = exec_module  # type: ignore[method-assign]
        return spec


def main(module: str, *argv: str) -> None:
    """Run ``module`` as `python -m` does and count, then write the counters as the last line
    of output."""
    meter = Meter()
    meter.start()
    try:
        sys.argv = [module, *argv]
        runpy.run_module(module, run_name="__main__", alter_sys=True)
        code: Any = 0
    except SystemExit as exc:
        code = exc.code
    meter.write(code)
