"""The measured half of `perfcounters`: counts what one command does, inside its own process.

Standard library only, and loaded by its path, never as `ddflow.services.perfcounters_child`:
importing the package first would hide what the command itself imports, and a name another
module bound with `from x import f` before the wrap would escape the count. So each counted
function is wrapped at the moment the command imports the module that defines it.
"""

from __future__ import annotations

import functools
import gc
import importlib
import importlib.abc
import importlib.util
import json
import os
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

NOT_EXERCISED = "not exercised"
#: Starts the last line of the child's output, the one that carries the counters.
MARK = "ddflow-counters "
#: The first word of a line that calls an MCP tool: `mcp TOOL [JSON arguments]`.
MCP = "mcp"

#: (counter, module that defines the function, dotted name in it).
WRAPPED: tuple[tuple[str, str, str], ...] = (
    ("reads", "ddflow.infra.log._read", "_ReadMixin._read_all_uncached"),
    ("folds", "ddflow.core.model", "fold"),
    ("plans", "ddflow.core.schedule", "plan"),
    ("shard_lists", "ddflow.infra.log._eventlog", "EventLog.shards"),
    ("appends", "ddflow.infra.log._eventlog", "EventLog._write"),
    ("event_locks", "ddflow.infra.log._eventlog", "_flock"),
)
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
        elif event == "open" and isinstance(args[0], (str, os.PathLike)):
            path = os.fspath(args[0])
            if path.endswith(".jsonl") and "/.ddflow/events/" in path.replace(os.sep, "/"):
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
            self.counts[counter] = 0
            setattr(owner, attr, self._counted(counter, getattr(owner, attr)))

    def _counted(self, counter: str, fn: Callable) -> Callable:
        @functools.wraps(fn)
        def counted(*args: Any, **kwargs: Any) -> Any:
            self.counts[counter] += 1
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
        self.names = {m for _c, m, _n in WRAPPED}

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


def call(repo: str, argv: list[str]) -> int:
    """Run ``argv`` as the shell or an MCP client would; its exit code."""
    if argv[:1] != [MCP]:
        # A bare option (`--version`) has a fast path that `--repo` would turn off.
        words = argv if argv[0].startswith("-") else ["--repo", repo, *argv]
        return int(importlib.import_module("ddflow.surfaces.startup").main(words))
    server = importlib.import_module("ddflow.surfaces.mcp").Server(Path(repo))
    params = {"name": argv[1], "arguments": json.loads(argv[2]) if argv[2:] else {}}
    reply = server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params})
    sys.stdout.write(json.dumps(reply))
    return int("error" in reply or bool(reply["result"].get("isError")))


def main(repo: str, *argv: str) -> None:
    """Count while the command runs, then write the counters as the last line of output."""
    meter = Meter()
    meter.start()
    try:
        code: Any = call(repo, list(argv))
    except SystemExit as exc:
        code = exc.code
    counts = {"exit": code or 0, **meter.report()}
    sys.stdout.write(f"\n{MARK}{json.dumps(counts)}\n")
