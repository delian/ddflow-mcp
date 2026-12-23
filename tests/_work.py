"""Budgets in work done, not in seconds (bugs Bf9c6a254ee, B61774e119c).

Elapsed and CPU time both stretch on a busy host, and ``_wait.slow_factor`` does not see it: at a
load of 100 on 192 cores it is 1.0 while a run takes two to five times longer. The number of Python
lines a call executes is the same on every run and every host, so a budget in lines fails when the
code does more work and only then. What it cannot see is work inside one C call (a sort, an ``in``
over a list), and it slows the measured code several times: measure a small input.

* ``lines_run(fn)`` -- count in this process;
* ``run_module(name, argv)`` / ``child_work(...)`` -- count a whole module run in a fresh
  interpreter, with the calls that WAIT (sleep, a child process, a connection) it made;
* ``slow_clock(monkeypatch)`` -- a host so slow that every look at a clock is a minute later, to
  prove that a budget does not read one.
"""

from __future__ import annotations

import json
import os
import runpy
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, NamedTuple

#: Audit events of calls that wait on something else: seconds that no line count shows. A sleep has
#: no event before Python 3.13, so `run_module` wraps ``time.sleep`` and records it by this name.
SLEEP = "time.sleep"
WAITS = ("subprocess.Popen", "os.posix_spawn", "os.fork", "socket.connect")
OUT_ENV = "DDFLOW_TEST_WORK_OUT"


class Work(NamedTuple):
    lines: int
    waits: list[str]  #: SLEEP and the WAITS events, in order
    opened: list[str]  #: every path opened


def lines_run(fn: Callable[[], Any]) -> tuple[int, Any]:
    """(Python lines ``fn()`` executed in this thread, what it returned)."""
    count = 0

    def trace(_frame, event, _arg):
        nonlocal count
        if event == "line":
            count += 1
        return trace

    before = sys.gettrace()
    sys.settrace(trace)
    try:
        got = fn()
    finally:
        sys.settrace(before)
    return count, got


def run_module(name: str, argv: list[str]) -> None:
    """In a child: run module ``name`` as ``python -m`` would, then write its `Work` to the file
    ``OUT_ENV`` names, also when the module ends the process with ``os._exit`` (argcomplete)."""
    count, waits, opened = 0, [], []
    real_exit, real_sleep = os._exit, time.sleep

    def trace(_frame, event, _arg):
        nonlocal count
        if event == "line":
            count += 1
        return trace

    def audit(event, args):
        if event in WAITS:
            waits.append(event)
        elif event == "open":
            opened.append(str(args[0]))

    def sleep(seconds: float) -> None:
        waits.append(SLEEP)
        real_sleep(seconds)

    def report() -> None:
        sys.settrace(None)
        seen = [count, list(waits), list(opened)]
        Path(os.environ[OUT_ENV]).write_text(json.dumps(seen), encoding="utf-8")

    def leave(code: int) -> None:
        report()
        real_exit(code)

    os._exit = leave  # type: ignore[assignment]
    time.sleep = sleep
    sys.argv = list(argv)
    sys.orig_argv = [sys.executable, "-m", name, *argv[1:]]  # what a real `-m` run shows
    sys.addaudithook(audit)
    sys.settrace(trace)
    try:
        runpy.run_module(name, run_name="__main__", alter_sys=True)
    finally:
        report()


def child_work(module: str, argv: list[str], out: Path) -> tuple[list[str], dict[str, str]]:
    """(the command, the extra environment) of a child that runs ``module`` through `run_module`;
    read its result with `read_work(out)`."""
    here = Path(__file__).resolve().parent
    path = os.pathsep.join([str(here.parent), str(here)])
    code = f"import _work; _work.run_module({module!r}, {argv!r})"
    return [sys.executable, "-c", code], {"PYTHONPATH": path, OUT_ENV: str(out)}


def read_work(out: Path) -> Work:
    return Work(*json.loads(out.read_text(encoding="utf-8")))


def slow_clock(monkeypatch) -> None:
    """Every reading of a clock a test could budget with is a minute after the one before."""
    late = [0.0]

    def slow(real):
        def read():
            late[0] += 60.0
            return real() + late[0]

        return read

    for name in ("monotonic", "perf_counter", "process_time"):
        monkeypatch.setattr(time, name, slow(getattr(time, name)))
