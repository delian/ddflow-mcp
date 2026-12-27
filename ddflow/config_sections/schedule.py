"""The `[schedule]` section: its dataclass, the values it accepts and its knob docs.

Re-exported from `ddflow.config`, which assembles `Config` from every section."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from ..adapters.optimizer import OPTIMIZERS
from ..adapters.schedule_keys import DEFAULT_ORDER
from ._docs import declare, int_at_least, knob

#: Every signal the adaptive flow controller can read: the host ones
#: (`core/flowcontrol.HOST_SIGNALS`, sampled by `infra/signals`) and the log-derived ones
#: (`core/flowsignals`). Spelled out here because `config` imports nothing;
#: tests/test_adaptive_config.py holds the three lists together.
FLOW_SIGNALS: tuple[str, ...] = (
    "load_per_core",
    "memory_pressure",
    "disk_pressure",
    "reviewer_latency_ratio",
    "gate_failure_rate",
    "gate_failure_ratio",
    "merge_failure_rate",
    "loop_findings",
    "independent_ready",
)
#: The marks a signal may carry, higher always worse: at or under `low` healthy, over
#: `high` bad, at or over `critical` (optional) pauses admission.
SIGNAL_MARKS = ("low", "high", "critical")
#: The knob's dotted name.
SIGNALS = "schedule.signals"


#: The shipped marks (D-adaptive-flow-accepted for load; D-unify 8 for the rest). Memory and
#: disk are pressures, `1 - free fraction`: free memory under 15% shrinks the limit and
#: under 5% pauses admission; free disk under 10% shrinks and under 3% pauses. The two
#: ratios are to the project's own baseline: over 2x shrinks. Each `low` is where the
#: signal counts as healthy again (a hysteresis band below `high`), so a value hovering
#: at the mark neither grows nor shrinks the limit.
SHIPPED_MARKS: dict[str, dict[str, float]] = {
    "load_per_core": {"low": 0.15, "high": 0.75},
    "memory_pressure": {"low": 0.75, "high": 0.85, "critical": 0.95},
    "disk_pressure": {"low": 0.85, "high": 0.90, "critical": 0.97},
    "reviewer_latency_ratio": {"low": 1.5, "high": 2.0},
    "gate_failure_ratio": {"low": 1.5, "high": 2.0},
}


def default_signals() -> dict[str, Any]:
    """The shipped `[schedule.signals]`: every signal enabled, with `SHIPPED_MARKS`. A
    signal with no marks (gate_failure_rate, merge_failure_rate, loop_findings,
    independent_ready) is read but never moves the limit until marks are set for it."""
    return {"enabled": list(FLOW_SIGNALS), **{k: dict(v) for k, v in SHIPPED_MARKS.items()}}


def strictest_signals(base: dict[str, Any]) -> dict[str, Any]:
    """What a `[schedule.signals]` table that is not valid in a config FILE falls back to
    (D-enum-fallback-strict: a typo can only make ddflow more careful): every signal
    enabled, and per signal the lower of each mark from the layers below (`base`) and the
    shipped default. The bad table's own numbers are not trusted at all.

    Lower marks are stricter (higher is always worse), and the result is valid: taken over
    tables each valid on its own, the lowest low is under the lowest high, and the lowest
    critical is not under it."""
    out: dict[str, Any] = {"enabled": list(FLOW_SIGNALS)}
    shipped = default_signals()
    for name in FLOW_SIGNALS:
        # Only a table that is valid on its own takes part: marks mixed from a partial
        # table (a `high` with no `low`) could invert the band. The loader only ever
        # passes validated layers, so this hardens the helper for direct callers.
        tables = [
            t
            for t in (base.get(name), shipped.get(name))
            if isinstance(t, dict) and not _signals_problem({name: t})
        ]
        marks = {
            m: min(vals)
            for m in SIGNAL_MARKS
            if (vals := [t[m] for t in tables if _number(t.get(m))])
        }
        if "low" in marks and "high" in marks:
            out[name] = marks
    return out


def merge_signals(base: dict[str, Any], layer: dict[str, Any]) -> dict[str, Any]:
    """`layer` over `base`: `enabled` replaced whole, each signal's marks merged mark by
    mark, so a local `high` keeps the committed `low`."""
    out = {k: (dict(v) if isinstance(v, dict) else v) for k, v in base.items()}
    for key, value in layer.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = {**out[key], **value}
        else:
            out[key] = dict(value) if isinstance(value, dict) else value
    return out


def _number(v: Any) -> bool:
    return isinstance(v, int | float) and not isinstance(v, bool)


def _signals_problem(v: Any) -> str:
    known = ", ".join(FLOW_SIGNALS)
    if not isinstance(v, dict):
        return "must be a table: enabled = [...] and one table of marks per signal"
    enabled = v.get("enabled", [])
    if not isinstance(enabled, list) or not all(isinstance(x, str) for x in enabled):
        return f"enabled must be a list of signal names drawn from {known}"
    if bad := [x for x in enabled if x not in FLOW_SIGNALS]:
        return f"unknown signal {bad[0]!r} in enabled; the signals are {known}"
    for name, marks in v.items():
        if name == "enabled":
            continue
        if name not in FLOW_SIGNALS:
            return f"unknown signal {name!r}; the signals are {known}"
        if not isinstance(marks, dict):
            return f"{name} must be a table of marks ({', '.join(SIGNAL_MARKS)})"
        if bad := [m for m in marks if m not in SIGNAL_MARKS]:
            return f"{name}.{bad[0]} is not a mark; a signal has {', '.join(SIGNAL_MARKS)}"
        if bad := [m for m, x in marks.items() if not _number(x)]:
            return f"{name}.{bad[0]} must be a number"
        low, high, crit = (marks.get(m) for m in SIGNAL_MARKS)
        if low is None or high is None:
            return f"{name} needs both a low and a high mark"
        if low > high:
            return f"{name}: low ({low}) must not exceed high ({high})"
        if crit is not None and crit < high:
            return f"{name}: critical ({crit}) must not be under high ({high})"
    return ""


#: Every ordering key a `[schedule].order` may name, spelled out because `config` imports
#: nothing; tests/test_schedule_order_knob.py holds it together with `core.schedule.KEYS`.
ORDER_KEYS: tuple[str, ...] = (
    "recover_first",
    "bugs_first",
    "unphased_first",
    "priority",
    "id",
    "critical_path",
    "waited",
    "phase_priority",
    "wave",
    "unlock",
)
#: The knobs' dotted names.
ORDER = "schedule.order"
ORDER_PIN = "schedule.order_pin"


def _keys_problem(v: Any, *, last_id: bool) -> str:
    known = ", ".join(ORDER_KEYS)
    if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
        return f"must be a list of ordering keys drawn from {known}"
    if bad := [x for x in v if x not in ORDER_KEYS]:
        return f"unknown ordering key {bad[0]!r}; the keys are {known}"
    if dup := [x for n, x in enumerate(v) if x in v[:n]]:
        return f"duplicate ordering key {dup[0]!r}; the keys are {known}"
    if last_id and "id" in v and v[-1] != "id":
        return f"`id` is the deterministic tie-break and must come last; the keys are {known}"
    return ""


def _order_problem(v: Any) -> str:
    return _keys_problem(v, last_id=True)


def _pin_problem(v: Any) -> str:
    if isinstance(v, list) and "id" in v:
        return "`id` is the deterministic tie-break and cannot be pinned; `order` holds it last"
    return _keys_problem(v, last_id=False)


def merge_pin(base: list[str], layer: list[str]) -> list[str]:
    """`order_pin` across layers, tighten-only: a layer's keys LEAD (a later layer is the
    more senior) and every key a lower layer pinned stays, so no layer can unpin."""
    return [*layer, *(k for k in base if k not in layer)]


def _optimizer_problem(name: Any) -> str:
    return (
        ""
        if isinstance(name, str) and name in OPTIMIZERS
        else f"unknown optimizer {name!r}: one of {', '.join(OPTIMIZERS)}"
    )


@declare("schedule")
@dataclass
class ScheduleConfig:
    """Dependency resolution and parallel fan-out."""

    #: auto | fixed: whether the number of items in flight adapts (D-adaptive-flow-accepted)
    parallel: str = knob(
        "auto",
        doc="'auto' (default) or 'fixed'. 'auto': the number of items in flight adapts between `max_parallel_min` and `max_parallel_max`, starting at `max_parallel_tasks` -- raised by one after `adapt_up_after_s` of healthy samples while the limit was binding, lowered by a quarter when a signal is bad on 3 of the last 4 samples -- and the limit is derived on this machine, never committed. 'fixed': `max_parallel_tasks` is the ceiling the signals may LOWER (down to `max_parallel_min`) under load, memory, disk, reviewer-latency or gate-failure pressure, and restore when calm -- never exceeding the fixed number. A shrink never touches a running lease; it only stops new admissions.",
        choices=("auto", "fixed"),
        strictest=(
            "fixed",
            "changes least -- max_parallel_tasks caps, and the signals only lower it under load, never raise it above the number",
        ),
    )
    #: the START value in auto, the ceiling in fixed
    max_parallel_tasks: int = knob(
        4,
        doc="How many items may be in flight at once, counted across the whole queue. Every live lease counts, worktree or not -- a review task occupies an agent just as a coding task does. In `parallel = 'auto'` (the default) this is the START value the adaptive limit begins from and returns to; in 'fixed' it is the CEILING the signals may lower (to `max_parallel_min`) under load and restore, never exceed. Distinct from worktree.max_parallel, which caps only the leases that made a tree.",
        check=int_at_least(1),
    )
    max_parallel_min: int = knob(
        2,
        doc="The floor of the adaptive limit (default 2, at least 1): however bad the signals, auto and fixed never offer fewer slots than this. Must not exceed `max_parallel_tasks` in auto.",
        check=int_at_least(1),
    )
    max_parallel_max: int = knob(
        8,
        doc="The ceiling of the adaptive limit (default 8, at least 1): auto never exceeds it, whatever the signals say. Must not be under `max_parallel_tasks` in auto. Machine sizing: set it in the local layer (`ddflow config --local --set schedule.max_parallel_max N`), which wins over the committed value.",
        check=int_at_least(1),
    )
    adapt_up_after_s: int = knob(
        600,
        doc="Seconds of all-healthy samples, with the limit actually binding (in flight reached it), before auto raises the limit by one (default 600). After a decrease no increase happens for twice this long.",
        check=int_at_least(0),
    )
    adapt_cooldown_s: int = knob(
        300,
        doc="Minimum seconds between two decreases of the adaptive limit (default 300), so one bad stretch lowers it once rather than to the floor.",
        check=int_at_least(0),
    )
    signal_interval_s: int = knob(
        60,
        doc="Seconds between two samples of the signals auto steers by (default 60, at least 1). Samples are taken opportunistically by next, brief, claim and heartbeat -- there is no daemon -- and kept in a git-ignored ring under .ddflow/local/flow/.",
        check=int_at_least(1),
    )
    #: `[schedule.signals]`: `enabled` (the signals the controller reads) and, per
    #: signal, its `low` / `high` / `critical` marks. Merged layer by layer over the
    #: shipped default, so setting one mark keeps the others.
    signals: dict[str, Any] = knob(
        factory=default_signals,
        doc="The `[schedule.signals]` table: `enabled`, the signals auto reads (default all: load_per_core, memory_pressure, disk_pressure, reviewer_latency_ratio, gate_failure_rate, gate_failure_ratio, merge_failure_rate, loop_findings, independent_ready), and per signal a table of marks, higher always worse: `low` (at or under it healthy), `high` (over it bad; between the two is the hysteresis band) and an optional `critical` (pauses admission for that evaluation). Shipped marks: load_per_core low 0.15, high 0.75; memory_pressure (1 - free memory) low 0.75, high 0.85, critical 0.95 -- free memory under 15% shrinks the limit, under 5% pauses admission; disk_pressure low 0.85, high 0.90, critical 0.97 -- free disk under 10% shrinks, under 3% pauses; reviewer_latency_ratio and gate_failure_ratio (each over the project's own 7-day baseline) low 1.5, high 2.0 -- over twice the usual shrinks. A signal with no marks (gate_failure_rate, merge_failure_rate, loop_findings, independent_ready) is read but never moves the limit. Layers merge mark by mark: `ddflow config --set schedule.signals.load_per_core.high 0.8` keeps the low mark. An unknown signal name is refused with this list by `config --set`; a table that is not valid in a config FILE does not stop ddflow loading: it is reported (stderr, doctor) and the strictest fallback applies -- every signal enabled, each mark the lower of the layers below and the shipped one.",
        check=_signals_problem,
    )
    ready_policy: str = knob(
        "deps_and_lease",
        doc="'deps_and_lease' (default) hides items another agent already leased; 'deps_only' shows them, for a human planning view.",
        choices=("deps_and_lease", "deps_only"),
        strictest=("deps_and_lease", "an item another agent leased is not offered"),
    )
    docs_ignore_phase_needs: bool = knob(
        True,
        doc="A task whose declared globs are all documents (`[gates].doc_globs`), or a research/doc task with no globs, does not inherit its phase's (or parent's) `needs`: a research or decision note under a phase that waits on another phase's code needs nothing from it, and was 'blocked' by '26 open task(s) inherited from P-x', claimable only with --force. Its own `needs` and the `decide` tag's rule are unchanged. `false` restores inheritance for every task.",
    )
    cycle_policy: str = knob(
        "error",
        doc="What to do when the dependency graph has a cycle. 'error' refuses to schedule, naming the cycle; 'warn' schedules the rest.",
        choices=("error", "warn"),
        strictest=("error", "a dependency cycle refuses scheduling"),
    )
    unknown_dep_policy: str = knob(
        "block",
        doc="A dependency on an id that does not exist. 'block' treats it as unmet so typos surface loudly; 'warn' ignores it. Blocking is the safe default.",
        choices=("block", "warn"),
        strictest=("block", "a dependency on an unknown id stays unmet"),
    )
    empty_phase: str = knob(
        "note",
        doc="How to report an OPEN phase with no task under it — work in the queue that `ddflow next` can never offer. 'note' (default) mentions it, 'problem' fails `doctor`, 'off' stays silent. Configurable because a project that files phases before breaking them down lives in this state on purpose, while one that does not has found a planning gap. A phase whose tasks are all FINISHED while the phase stays open is always a problem and is not covered by this knob: it is not a workflow style, it is a queue held open by an item nobody can act on.",
        choices=("note", "problem", "off"),
        strictest=("problem", "an open phase with no task fails doctor"),
    )
    phase_full_suite: str = knob(
        "require",
        doc="Whether a PHASE can complete before the FULL test suite has passed on its merged tree (D-gate-economy-r3: items run only the tests they reach). 'require' (default): `complete <phase>` is refused unless the `integration_tests` cadence (`ddflow cadence --ran integration_tests`, recorded by every passing `ddflow ci run --full`, including the merge queue's batch run) was recorded after the last merge of the phase's tasks. 'run': ddflow runs `ci run --full` itself when there is no such pass, and records it. 'off': not checked. `--force` overrides a refusal and the override is recorded.",
        choices=("off", "require", "run"),
        strictest=("require", "a phase closes only on a full-suite pass"),
    )
    auto_order: str = knob(
        "propose",
        doc="What ddflow does about a lease deadlock (a cycle of agents waiting on each other's files) that nothing declared: 'propose' (default) reports the `needs` edge it would add; 'apply' adds it, as a logged task.updated event marked auto-order, so the circle cannot recur (`ddflow update --needs` drops it); 'off' does nothing. It never touches a done, abandoned or decide item, an item tagged no-auto-order, or adds an edge that would close a needs cycle.",
        choices=("off", "propose", "apply"),
        strictest=("propose", "a deadlock is reported, never rewired by a typo"),
    )
    optimizer: str = knob(
        "greedy-v1",
        doc="Which optimizer orders the ready set and cuts it to the free slots (default `greedy-v1`: ranks by the `order` keys, then a greedy cut that never offers two overlapping items). An unknown name is refused with the names known. An optimizer only reorders and cuts: hard constraints stay `needs` and `globs`.",
        check=_optimizer_problem,
    )
    order: list[str] = knob(
        factory=lambda: list(DEFAULT_ORDER),
        doc="The ordering keys the default optimizer ranks ready work by, left to right (default [recover_first, bugs_first, unphased_first, priority, id]: an interrupted item first, then bug fixes, then a task under no phase, then priority ascending, then id). Selectable keys: recover_first, bugs_first, unphased_first, priority, id, and the opt-in critical_path (on the longest dependency chain first), waited (filed longest ago first), phase_priority (the owning phase's priority ascending), wave (wave:N ascending, unstamped last) and unlock (transitive unlock count descending: the item whose completion lets the most open tasks start ranks first). `id` is the deterministic tie-break: it is always last (omitted, it is appended; anywhere else, refused). An unknown or repeated key is refused naming the known ones. `bugs_first = false` is the shortcut that makes the `bugs_first` key neutral. Keys `order_pin` names lead whatever is set here. `swarm-v1` ranks critical-path and longest-waiting first, then by these keys.",
        check=_order_problem,
    )
    order_pin: list[str] = knob(
        factory=list,
        doc="Ordering keys pinned to the HEAD of the order (default none), in this order, ahead of whatever `order` says. Tighten-only across layers: a layer's keys lead and what a lower layer pinned stays, so no layer can REMOVE a lower layer's pin -- but a more-senior layer that pins a different key leads it, so a company floor keeps `bugs_first` pinned, not necessarily first. Same names as `order`, minus `id` (the tie-break is always last and cannot be pinned).",
        check=_pin_problem,
    )
    bugs_first: bool = knob(
        True,
        doc="Offer bug fixes before features (default true). A task is a bug fix when it carries one of `[flow] bugfix_tags` or `hotfix_tags`, or an OPEN bug record names it (`ddflow bug found --item`). Priority still orders bugs among themselves and features among themselves, and the parallelism cap hands its slots to bugs first -- so a standing bug is fixed before more features are built on it. `false` makes the `bugs_first` key neutral (`order` still ranks `recover_first` and `unphased_first` ahead of it).",
    )
    reserved_slots: int = knob(
        0,
        doc="How many slots of the parallelism limit only reserved work may take (default 0): bug fixes (as `bugs_first` defines them, whether or not it is on) and tasks tagged `reserved_tags`. Ordinary work holds at most limit minus this; a reserved slot with no such work stays free, and reserved work may also use any ordinary slot. `worktree.max_parallel` keeps the same share. One slot of a cap always stays ordinary. `next`, `status` and `brief` say what is reserved.",
        check=int_at_least(0),
    )
    reserved_tags: list[str] = knob(
        factory=lambda: ["ddflow-gap"],
        doc='Tags that make a task reserved work for `reserved_slots`, beside bug fixes (default ["ddflow-gap"]).',
    )
    dx_priority: int = knob(
        8,
        doc="The priority a task gets when filed with none and it is a DX task: tagged one of dx_tags, or its id starts with dx_id_prefix (default 8, lower is offered first). Before this, DX and fix tasks filed without `--priority` landed at 100, behind all feature work (26 DX and 6 fix tasks, 2026-10-16). An explicit `--priority`, 100 included, is never changed.",
        check=int_at_least(0),
    )
    bug_priority: int = knob(
        10,
        doc="The priority a task gets when filed with none and it is a bug fix: tagged one of `[flow] bugfix_tags` or `hotfix_tags` (default 10, lower is offered first). The fix task `bug found` files takes the item's priority when it is not the generic 100, else this. An explicit `--priority` is never changed; `plan check` warns about one filed at the generic 100.",
        check=int_at_least(0),
    )
    dx_tags: list[str] = knob(
        factory=lambda: ["dx"],
        doc='Tags that make a task a DX task for dx_priority (default ["dx"]); an id starting with dx_id_prefix counts too. `plan check` warns about one filed at the generic priority 100.',
    )
    dx_id_prefix: str = knob(
        "DX-",
        doc='An id starting with this makes a task a DX task for dx_priority (default `DX-`, the convention for ddflow defects and developer-experience tasks); "" turns the id rule off and leaves dx_tags alone. A task that is both a DX task and a bug fix takes dx_priority.',
    )
    blocked_after_s: int = knob(
        600,
        doc="Seconds an approval or question must wait for a person before its lane counts as BLOCKED (default 600; 0: at once); a recorded wait on another item or locked file blocks at once. `lanes`, `status` and `brief` show a blocked lane as waiting. A silent lane, a lane running a gate or a job, a quota pause and a parked item are never blocked.",
        check=int_at_least(0),
    )
    #: `name=capacity` for each physical resource items may declare.
    resources: list[str] = knob(
        factory=list,
        doc='Capacities of the physical resources work may declare with `--resources`, as `name=capacity`: ["gpu=8", "vllm-fleet=1"]. A claim is refused (exit 3) when the live leases\' declared use of a resource plus its own would exceed the capacity -- counted across EVERY holder, because a GPU does not care which agent is using it. A resource named nowhere here has capacity 1: exclusive. Globs keep two agents out of one file; this keeps two agents from both starting an 8-GPU run on an 8-GPU box.',
    )
    #: `name=path` for sibling repositories whose items `needs` may name as `name:ID`.
    repos: list[str] = knob(
        factory=list,
        doc='Sibling repositories a dependency may point into, as `name=path` (relative to this repository\'s root): ["run_nemo_run=../run_nemo_run"]. Then `needs = ["run_nemo_run:132.D"]` waits for item 132.D THERE to be done. `ddflow external sync` reads their logs and records what it observed in this one, so readiness is decided from a dated fact and never by reaching into another repository mid-decision. An unobserved external dependency is unmet.',
    )
