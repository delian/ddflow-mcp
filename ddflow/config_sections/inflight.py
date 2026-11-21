"""The `[inflight]` section: a later identical suite request waits for the running one and shares
its result (SEG-inflight-registry).

Re-exported from `ddflow.config`, which assembles `Config` from every section."""

from __future__ import annotations

from dataclasses import dataclass

from ._docs import declare, int_at_least, knob


def _positive_number(v: object) -> str:
    ok = isinstance(v, int | float) and not isinstance(v, bool) and v > 0
    return "" if ok else "must be a number above 0"


@declare("inflight")
@dataclass
class InflightConfig:
    """The registry of gate runs in flight, under the git-ignored `.ddflow/local/inflight` of the project."""

    enabled: bool = knob(
        True,
        doc="Whether a `ci` or `unit_tests` command gate whose result key (the `[resultcache]` key: code tree, gate, command, Python, lock files, `env_vars`) is already RUNNING waits for that run and takes its result, instead of starting a duplicate suite. The result is shared only when the key matches exactly, never across trees or projects. The first run's failure is not hidden: every waiter is told `failed` with the same evidence, however `[resultcache].reuse_failed` is set. The owner is an flock, so a killed owner frees it and the next waiter runs the gate itself. false: every request runs.",
    )
    wait_s: int = knob(
        3600,
        doc="Seconds a request waits for the run already in flight before it gives up on sharing (the gate is then recorded `unavailable` with the holder named, never `passed`). At least 1.",
        check=int_at_least(1),
    )
    poll_s: float = knob(
        0.5,
        doc="Seconds between two looks of a waiting request at the run in flight. Above 0.",
        check=_positive_number,
    )
    stale_s: int = knob(
        86400,
        doc="Seconds after which an entry of the registry whose owner is gone (a dead process) or whose shared result nobody can still be waiting for is removed. At least 1.",
        check=int_at_least(1),
    )
