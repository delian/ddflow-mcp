"""The `[procs]` section: the process ledger and its reaper (PROC-ledger-reaper).

Re-exported from `ddflow.config`, which assembles `Config` from every section."""

from __future__ import annotations

from dataclasses import dataclass

from ._docs import declare, int_at_least, int_between, knob


def _lookalike(value):
    """A list of non-empty text patterns."""
    if not isinstance(value, (list, tuple)):
        return [], [
            f"lookalike must be a list of command-line fragments, not {type(value).__name__}"
        ]
    kept = [x for x in value if isinstance(x, str) and x.strip()]
    return kept, [f"lookalike entry {x!r} is not non-empty text" for x in value if x not in kept]


@declare("procs")
@dataclass
class ProcsConfig:
    """Which processes ddflow records, and how it stops the orphans among them."""

    reap: str = knob(
        "request",
        doc="May ddflow stop an orphaned process of its own ledger: 'request' (default) when someone runs `ddflow procs --reap` (CLI) or `ddflow_view action=procs reap=true` (MCP); 'auto' also lets `ddflow cleanup --apply` run one bounded pass without being asked (opt-in; it tells what it stopped, in its output and the caller's inbox); 'off' never. Only a process the ledger shows ddflow started (boot id + pid + kernel start time re-checked at the moment of the signal, with its owner gone) is ever signalled: SIGTERM, the grace, then SIGKILL. A recycled pid, a changed command line, a live owner, this process and its own group are never signalled, and a process of unknown origin is only LISTED, never stopped. No automatic pass runs: nothing reaps unless asked. Change it for the project (`ddflow config procs.reap ...`), for this machine (add --local), per run (DDFLOW_PROCS_REAP), or over MCP with `ddflow_configure`; an organisation locks it in its shared config.",
        choices=("request", "auto", "off"),
        strictest=("off", "no process is ever stopped by ddflow's reaper"),
    )
    grace_s: int = knob(
        5,
        doc="Seconds a process gets after SIGTERM before SIGKILL, and the longest one reap waits for it to go. 0 sends SIGKILL at once after the first signal. Change it for the project (`ddflow config procs.grace_s ...`), for this machine (add --local), per run (DDFLOW_PROCS_GRACE_S), or over MCP with `ddflow_configure`.",
        check=int_at_least(0),
    )
    max_per_pass: int = knob(
        20,
        doc="At most this many orphans are stopped in one `ddflow procs --reap`; the rest wait for the next run, so one pass has a bound. Change it for the project (`ddflow config procs.max_per_pass ...`), for this machine (add --local), per run (DDFLOW_PROCS_MAX_PER_PASS), or over MCP with `ddflow_configure`.",
        check=int_at_least(1),
    )
    max_age_s: int = knob(
        0,
        doc="A durable or shared-daemon process whose owner is gone, or any ledgered process with no owner process to watch, is an orphan once it has run this many seconds. 0 (default) never: such a process is then only listed as kept. A process whose owner is alive is never an orphan, however old. Change it for the project (`ddflow config procs.max_age_s ...`), for this machine (add --local), per run (DDFLOW_PROCS_MAX_AGE_S), or over MCP with `ddflow_configure`.",
        check=int_at_least(0),
    )
    lookalike: list[str] = knob(
        factory=lambda: ["roborev daemon"],
        doc="Command-line fragments of companion daemons worth NAMING when one runs that the ledger did not record: `ddflow procs --lookalikes` lists them with pid, command, working directory and one line a person can run to stop each. They are a list for a person, never a licence to stop anything: the reaper never matches a process by its command. An empty list lists none. Change it for the project (`ddflow config procs.lookalike ...`), for this machine (add --local), per run (DDFLOW_PROCS_LOOKALIKE), or over MCP with `ddflow_configure`.",
        members=_lookalike,
    )
    containment_floor: int = knob(
        0,
        doc="The least containment tier ddflow accepts for a process it starts that dies with its owner (0..3): 3 a transient systemd user scope, 2 a delegated cgroup, 1 a subreaper supervisor, 0 the process group with an owner watcher. A host that offers less than a floor above 0 is REFUSED by the decision (`ddflow.adapters.contain.decide`, with the tier it has) instead of falling back silently; a spawn site refuses once it consults that decision, and `ddflow procs` shows the decision per lifetime today. 0 (default) accepts any tier, even none; `ddflow procs` shows what this host offers. A durable process is never contained. Change it for the project (`ddflow config procs.containment_floor ...`), for this machine (add --local), per run (DDFLOW_PROCS_CONTAINMENT_FLOOR), or over MCP with `ddflow_configure`.",
        check=int_between(0, 3),
    )
