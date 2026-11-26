"""The `[watch]` section: what an upstream-change watch may read and how much (P-schedule.watch).

Re-exported from `ddflow.config`, which assembles `Config` from every section. A watch NEVER installs
anything: it reads one value from a source and, when it changed, files a proposal item. Network and
commands are operator-defined: nothing is fetched or run for a definition in a committed file until the
operator allowed the host or the program here (operator-only knobs)."""

from __future__ import annotations

from dataclasses import dataclass

from ._docs import declare, int_between, knob


@declare("watch")
@dataclass
class WatchConfig:
    """Upstream-change watches (`.ddflow/watches/<id>.toml`): the allow-lists and the bounds."""

    allowed_hosts: list[str] = knob(
        factory=list,
        doc="Host names an `http` watch may fetch from (exact names, e.g. `pypi.org`, `api.github.com`). Empty (the default): no http watch reads anything and each reports `unavailable`. Operator-only: a committed project file cannot widen it, so a cloned project cannot make ddflow call out.",
        operator_only=True,
    )
    allowed_commands: list[str] = knob(
        factory=list,
        doc="Program names a `command` watch may run (bare names found on PATH, e.g. `git`, `npm`; run as an argv, never through a shell). Empty (the default): no command watch runs and each reports `unavailable`. Operator-only, like `allowed_hosts`.",
        operator_only=True,
    )
    timeout_s: int = knob(
        10,
        doc="Seconds one watch source may take (an http request, a command) before it is `unavailable`. An integer from 1 to 120.",
        check=int_between(1, 120),
    )
    max_bytes: int = knob(
        200_000,
        doc="The most bytes read from one source (an http body, command output, a file); a source that is larger is read up to this and the cut is said. An integer from 1024 to 5000000.",
        check=int_between(1024, 5_000_000),
    )
    max_value_chars: int = knob(
        512,
        doc="The longest value a watch records and shows in a proposal (a longer one is cut, with its digest kept for comparison). An integer from 16 to 4096.",
        check=int_between(16, 4096),
    )
    max_per_tick: int = knob(
        10,
        doc="How many due watches one schedule tick may read; the rest wait for the next tick. An integer from 0 to 200; 0 stops every watch without disabling any.",
        check=int_between(0, 200),
    )
    min_interval_s: int = knob(
        3600,
        doc="The shortest time between two reads of one watch, whatever its own `interval_s` says (a floor against hammering a source). An integer from 60 to 2592000.",
        check=int_between(60, 2_592_000),
    )
    silent_after_reads: int = knob(
        3,
        doc="After this many reads in a row that could not be made (`unavailable`), `ddflow doctor` notes the watch as silent, with its owner, the next call (`ddflow schedule watch check <id>`) and a dedupe key that stays the same until the watch reads again, and the schedule alert stage tells a subscribed agent once. An integer from 0 to 1000; 0 never notes a silent watch.",
        check=int_between(0, 1000),
    )
