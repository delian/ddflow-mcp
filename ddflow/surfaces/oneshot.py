"""Short commands leave the collector off and end without tearing their objects down
(PP-gc-oneshot).

A command loads the log into millions of objects, answers, and throws them all away. One full
collection of them costs seconds and finds nothing; the interpreter's shutdown then frees them
one by one. Together that was a quarter of a `session prompt`. So a command of `SHORT` runs with
the collector off and, once everything a shutdown would still do for it is done, ends the process.

Only for a process that IS one command: `ddflow.surfaces.startup.main` called with no words, as
the installed script and `python -m ddflow` do. A caller inside a longer process (the MCP server,
an embedding program, the suite) passes its words and gets neither. A command joins `SHORT` when
its peak memory with the collector off was measured on a real log and it runs nothing for long.
What the command does and prints is the same either way.

Ports and adapters: a surface module, since only the entry point knows what the process is. It
reuses `adapters.proc.hard_exit` and the index port's adapter (`adapters.indexdb.close_all`, new,
which closes what `connect` opened); no new port.
"""

from __future__ import annotations

import atexit
import contextlib
import gc
import sys
import threading
from collections.abc import Sequence

from ..adapters import indexdb
from ..adapters.proc import hard_exit

#: Command paths as `registry.parsed_path` gives them. Measured 2026-12-24 on a log of 350k
#: events: peak memory within 1% of a run with the collector on. Not `lanes`: `--watch` and
#: `--attach` stay, and its views start and stop work.
SHORT = frozenset(
    {
        ("show",), ("list",), ("next",), ("status",), ("brief",), ("search",), ("recall",),
        ("similar",), ("coordinator-report",), ("update",), ("heartbeat",),
        ("bug", "search"), ("phase", "list"), ("plan", "request"), ("task", "add"),
        ("gate", "status"), ("gate", "record"),
        ("session", "list"), ("session", "prompt"), ("session", "note"),
        ("approvals", "list"), ("approvals", "question"),
    }
)  # fmt: skip
#: The hook events that are short: the others may run other work before they answer.
SHORT_HOOKS = frozenset({"prompt"})


class _Run:
    """What this process is."""

    #: It runs one command line and ends with it (`own_process`).
    single = False
    #: That command is a short one (`begin`).
    short = False
    #: The collector was on before `begin` turned it off.
    collector = False


def own_process() -> None:
    """This process runs one command line and ends with it."""
    _Run.single = True


def begin(path: Sequence[str], hook_event: str = "") -> None:
    """The command of this process is known: a short one runs with the collector off."""
    words = tuple(path)
    if _Run.single and (words in SHORT or (words[:1] == ("hooks",) and hook_event in SHORT_HOOKS)):
        _Run.short, _Run.collector = True, gc.isenabled()
        gc.disable()


def _unfinished() -> bool:
    """Is a thread running that the interpreter would wait for?"""
    return any(t is not threading.main_thread() and not t.daemon for t in threading.enumerate())


def leave(code: int) -> None:
    """End the process with ``code`` when that loses nothing; return, for the ordinary
    shutdown and with the collector as it was, when the command is not a short one or anything
    stands in the way. A failure below ends nothing: the shutdown meets it again and reports it."""
    if not _Run.short:
        return
    with contextlib.suppress(Exception):
        if not _unfinished():
            atexit._run_exitfuncs()  # temporary directories, logging: once, not run again
            indexdb.close_all()  # the last connection to close folds the write-ahead log in
            sys.stdout.flush()
            sys.stderr.flush()
            if not _unfinished():  # none that a handler started
                hard_exit(int(code or 0) & 0xFF)
    if _Run.collector:
        gc.enable()
