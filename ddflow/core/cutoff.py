"""The signals that mean a command was CUT OFF from outside, not a verdict.

A harness timeout (SIGTERM), a hangup, an interrupt, a quit or a SIGKILL ends a run before it
finishes. A crash (SIGSEGV, SIGABRT, SIGBUS, SIGFPE, SIGILL) is the command's own failure and is
not in this set. Shared by the kill facts a run records (`services.gates.kill_facts`) and the
killed-run report (`services.metrics.killed_runs`), which may not import each other's layer.
"""

from __future__ import annotations

from ..adapters.proc import CAPTURED_SIGNALS

CUT_OFF: frozenset[str] = frozenset((*CAPTURED_SIGNALS, "SIGQUIT", "SIGKILL"))
