"""The `metrics` command, declared once: the summary, forecast, retro, skips, lanes, stages, locks and swarm views.

`surfaces/parsers/metrics.py` registers the command-line half and `surfaces/tools/__init__.py`
takes the MCP entry (D-unify 4). Read-only: it appends no event and starts no process.
"""

from __future__ import annotations

from ...core.metrics import VIEWS
from ..registry import Command, Param, by_tool
from ..tools._common import _api


def _text(out, a) -> str:
    """The human form is built by the service (`text`), shared by both surfaces."""
    return out.data["text"]


COMMANDS: tuple[Command, ...] = (
    Command(
        path=("metrics",),
        summary="metrics from the log: cycle time, review rounds, waits; `forecast`, `retro <id>`, `skips`",
        tool="ddflow_metrics",
        description=(
            "Metrics derived from the event log, read-only. view=summary (default): cycle time, "
            "time per gate, review rounds per item, gate failure/skip/unavailable rates (group_by "
            "gate, reviewer, agent, kind or phase), queue and glob-conflict wait, rework. "
            "view=forecast: the critical-path ETA of a phase as a P50..P90 estimate. "
            "view=retro + item: that item's timeline and its biggest gap (why it was slow). "
            "view=queue: tasks, bugs, phases, waves, priority, longest chain, changes since. "
            "view=skips: the gate-skip audit. view=lanes: lane utilisation on an hourly grid. "
            "view=stages: the cycle-time split (queue wait, lease wait, implement, per-gate run and "
            "host-lock wait, review wait, merge wait, claim to merge, rework rounds, gate re-runs), "
            "group_by phase, kind, size (changed lines) or agent; stages whose events ddflow does "
            "not record yet are listed as not measured, never 0. "
            "view=locks: what the leases cost (hold split: claim to first gate, gates, reviews, last "
            "review to release, after merge; claim waits and false serialization; declared versus "
            "written files; merge-tree conflict and red-main rates) and whether the recorded "
            "falsifiers tripped, with the call that switches back to strict locking. "
            "view=swarm: the baseline a lane fleet must beat: merged items per hour, rework rate, "
            "agent-hours per item, critical-path slack. "
            "view=tiny: one-line versions of the summary figures. "
            "view=paths: each item's workflow path (process vs record steps) and the burst union of "
            "concurrent process time. view=variants: the directly-follows gate graph, top variants, "
            "burst overlap, superseded passes and out-of-order runs. "
            "view=slo: the service-level indicators ddflow tracks for itself. "
            "view=batch: the size-bucket tables behind batched gates (review runs and minutes "
            "by changed lines, findings per run, findings confirmed/refuted by size, lock wait). "
            "view=suitewaste: why whole-suite runs happen (first run on a code tree, reruns on an "
            "equal tree, after a baseline-red verdict, unplaced) with runs, suite and queue minutes "
            "and the avoidable share. "
            "view=killed: gate runs and reviews cut off by a signal (SIGTERM/SIGHUP/SIGINT or a "
            "command killed by one), grouped by the sender's process name and by gate, with the "
            "hours of work lost; kills recorded before sender facts are counted as unknown, never "
            "dropped ([gates].record_kill_facts). Use since to bound the window. "
            "view=contention: lease refusals (a claim, or a commit of a wider glob set) grouped by "
            "the contended glob and the refusing kind, plus the split/hot-file research trigger: a "
            "(glob, kind) signature past [metrics].contention_threshold files a DX-split-hot-file "
            "research task after its backoff window ([metrics].contention_backoff_min_s .. _max_s); "
            "--trigger file the tasks due. "
            "view=estimate: compare filed and calibrated planning estimates against completed "
            "landings after the calibration cutoff. --since and --phase narrow the comparison. "
            "A figure under [metrics].min_samples is n/a, never 0; exit 2 = not enough data."
        ),
        call=lambda repo, a, agent: _api().run_metrics(
            repo,
            view=a.get("view") or "summary",
            item=a.get("item") or "",
            phase=a.get("phase") or "",
            since=a.get("since") or "",
            group_by=a.get("group_by") or "",
            trigger=a.get("trigger") or False,
            full=a.get("full") or False,
            agent=agent,
        ),
        payload=("view", "now", "phase", "since", "metrics", "text"),
        render=_text,
        params=(
            Param(
                "view",
                help="summary (default), queue, forecast, retro, skips, lanes, stages, locks, tiny, paths, variants, swarm, slo, batch, suitewaste, killed, contention or estimate.",
                cli_help="summary (default), queue, forecast, retro <id>, skips, lanes, stages, locks, tiny, paths, variants, swarm, slo, batch, suitewaste, killed, contention or estimate",
                positional=True,
                nargs="?",
                choices=VIEWS,
                default=None,
            ),
            Param(
                "item",
                help="The item to look back on; with view=retro.",
                cli_help="with retro: the item id",
                positional=True,
                nargs="?",
                default=None,
            ),
            Param(
                "phase",
                help="Limit to one phase (and, for forecast, its critical path).",
                cli_help="limit to one phase",
                default="",
            ),
            Param(
                "since",
                help="Only what happened since: a duration back from now (7d, 12h) or a date YYYY-MM-DD.",
                cli_help="only since a duration back (7d, 12h) or a date YYYY-MM-DD",
                default="",
            ),
            Param(
                "group_by",
                help="Group the outcome rates by gate (default), reviewer, agent, kind or phase; with stages: phase, kind, size or agent.",
                cli_help="group outcome rates by gate (default), reviewer, agent, kind or phase; stages: phase, kind, size, agent",
                default="",
            ),
            Param(
                "trigger",
                type="boolean",
                help="With view=contention: file the DX-split-hot-file research task for each signature due, instead of only naming it (deterministic ids file nothing twice).",
                cli_help="with contention: file the research task for each due signature",
                default=None,
            ),
            Param(
                "full",
                type="boolean",
                help="With view=queue: every row.",
                cli_help="with queue: every row, not [delta].rows of each",
                default=None,
            ),
        ),
    ),
)

BY_TOOL = by_tool(COMMANDS)
