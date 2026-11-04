"""The pytest worker count, computed when the tests run (D-agent-test-etiquette).

``workers = clamp(floor(cores * load_high - loadavg), [ci].min_workers, [ci].max_workers)``,
cut when memory is short and never above the number of test files; ``[ci].workers = N``
fixes it. The inputs come from ``infra/signals`` and are returned with the answer so the
gate evidence can show how it was reached. A command spells the count ``{workers}``."""

from __future__ import annotations

import math
import os
import re
import shlex
from dataclasses import dataclass, field
from typing import Any

from ..infra import signals as S

PLACEHOLDER = "{workers}"
#: `shlex.join` quotes the braces, so a joined command carries the quoted form.
_FORMS = (f"'{PLACEHOLDER}'", f'"{PLACEHOLDER}"', PLACEHOLDER)  # quoted first
_TEST_FILE = re.compile(r"(?:^|/)(?:test_[^/]*|[^/]*_test)\.py(?:::.*)?$")
#: Without a load reading the count is the old fixed ceiling agents were held to.
UNKNOWN_LOAD_WORKERS = 16


@dataclass(frozen=True)
class Workers:
    n: int
    inputs: dict[str, Any] = field(default_factory=dict)


def _mark(cfg: Any, signal: str, name: str, default: float | None) -> float | None:
    marks = (getattr(cfg.schedule, "signals", None) or {}).get(signal) or {}
    value = marks.get(name, default)
    return float(value) if isinstance(value, (int, float)) else default


def _under_memory_pressure(
    cfg: Any, n: int, lo: int, held: int, free: float | None, inputs: dict
) -> int:
    """``n`` cut by memory pressure: halved (not below ``held``, the suite holder's floor) above
    the high mark, the minimum ``lo`` at the critical one."""
    if free is None:
        return n
    pressure = 1.0 - free
    crit = _mark(cfg, "memory_pressure", "critical", 0.95)
    warn = _mark(cfg, "memory_pressure", "high", 0.85)
    if crit is not None and pressure >= crit:
        inputs["memory"] = "critical: minimum"
        return lo
    if warn is not None and pressure > warn:
        inputs["memory"] = "high: halved"
        return max(held, n // 2)
    return n


def compute(cfg: Any, files: int | None = None, *, source: S.SignalSource | None = None,
            cores: int | None = None, holding_suite: bool = False) -> Workers:  # fmt: skip
    """The worker count for ``files`` test files on this host, now, with its inputs.
    ``holding_suite``: the run holds the host-wide full-suite lock, so load never cuts it
    below ``[ci].suite_min_workers`` -- every other suite queues for as long as it runs."""
    ci = cfg.ci
    lo, hi = max(1, int(ci.min_workers)), max(1, int(ci.max_workers))
    hi = max(lo, hi)
    held = min(hi, max(lo, int(ci.suite_min_workers or 1))) if holding_suite else lo
    setting = str(ci.workers or "").strip().lower() or "auto"
    inputs: dict[str, Any] = {"setting": setting, "min": lo, "max": hi, "files": files}
    if setting != "auto":
        n = int(setting) if setting.isdigit() and int(setting) > 0 else 1
        if files is not None:
            n = min(n, files)
        return Workers(max(1, n), {**inputs, "rule": "fixed by [ci].workers"})
    cores = cores or os.cpu_count() or 1
    values = (source or S.HostSignals()).sample()
    load, free = values.get("load"), values.get("memory_free_frac")
    high = _mark(cfg, "load_per_core", "high", 0.75) or 0.75
    inputs.update(cores=cores, load_high=high, load_per_core=load, memory_free_frac=free)
    if load is None:
        n = max(lo, min(hi, UNKNOWN_LOAD_WORKERS))
        inputs["rule"] = f"load unavailable: at most {UNKNOWN_LOAD_WORKERS}"
    else:
        loadavg = load * cores
        inputs["loadavg"] = round(loadavg, 2)
        n = max(held, min(hi, math.floor(cores * high - loadavg)))
        inputs["rule"] = "floor(cores * load_high - loadavg), clamped"
        if held > lo:
            inputs["suite_floor"] = held
    n = _under_memory_pressure(cfg, n, lo, held, free, inputs)
    if files is not None:
        n = min(n, files)
    n = max(1, n)
    return Workers(n, inputs)


#: Options whose value is a path to leave OUT or look at, never a test to run.
_NOT_SELECTED = frozenset({"--ignore", "--ignore-glob", "--deselect", "-c", "--rootdir",
                           "--confcutdir", "-p", "-o", "-k", "-m", "--junitxml"})  # fmt: skip


def count_test_files(command: str) -> int | None:
    """How many distinct test files ``command`` selects; None when it names none (a
    directory run). An option's value (`--ignore=tests/test_x.py`) is not a selection."""
    try:
        tokens = shlex.split(command)
    except ValueError:
        return None
    found: set[str] = set()
    for i, t in enumerate(tokens):
        if t.startswith("-") or (i > 0 and tokens[i - 1] in _NOT_SELECTED):
            continue
        if _TEST_FILE.search(t):
            found.add(t.partition("::")[0])
    return len(found) or None


def uses(command: str) -> bool:
    return any(f in command for f in _FORMS)


def resolve(command: str, cfg: Any, files: int | None = None, *, source: Any = None,
            cores: int | None = None, holding_suite: bool = False
            ) -> tuple[str, Workers | None]:  # fmt: skip
    """``command`` with ``{workers}`` replaced; the Workers used (None: it had none)."""
    if not uses(command):
        return command, None
    w = compute(cfg, files if files is not None else count_test_files(command), source=source,
                cores=cores, holding_suite=holding_suite)  # fmt: skip
    for form in _FORMS:
        command = command.replace(form, str(w.n))
    return command, w


_AUTO = re.compile(r"(?<![\w-])-n\s+auto(?![\w-])")


def timeout_for(declared_s: int, workers: Workers | None, cfg: Any) -> int:
    """The wall-clock budget for one command gate's run, corrected for a loaded host
    (B2efda94671): a run cut below `[ci].max_workers` because the host is loaded or memory
    is short is proportionally slower — fewer workers carry the same suite — so a timeout
    sized for an idle host dead-ends the gate in `unavailable` ("timed out") before it can
    record a real outcome the baseline-red machinery could accept. The budget is scaled up by
    the cut and capped at `[gates].max_run_timeout_s`; a run at the cap (no cut) keeps
    `declared_s` unchanged. `workers` is the `Workers` the gate command was resolved with."""
    if declared_s <= 0:
        return declared_s
    cap = int(cfg.gates.max_run_timeout_s or declared_s)
    hi = workers.inputs.get("max") if workers is not None else 0
    if hi and 0 < workers.n < hi:
        scaled = int(declared_s * hi / workers.n)
        return max(declared_s, min(cap, scaled))
    return declared_s


_CI_TIMEOUT = re.compile(r"(?<![\w-])--timeout(?:=|\s+)[\"']?(\d+)")


def queue_budget_s(command: str, cfg: Any) -> int:
    """Seconds a `ddflow ci run` command may queue for the host suite lock INSIDE the gate's own
    timer (B2efda94671): its `--timeout N` override (the inner wait limit, `ci.runner._lock_wait`),
    else `[ci].suite_wait_s`. The gate adds it to the run's timeout, so queueing never eats the
    run's own budget."""
    m = _CI_TIMEOUT.search(re.split(r"\s--(?:\s|$)", command, maxsplit=1)[0])  # not a nested run's
    return int(m.group(1)) if m else int(cfg.ci.suite_wait_s)


def localize_auto(text: str, cfg: Any, *, source: Any = None, cores: int | None = None,
                  holding_suite: bool = False,
                  files: int | None = None) -> tuple[str, Workers | None]:  # fmt: skip
    """``text`` (a pre-commit config) with each ``-n auto`` replaced by the computed count.
    ``auto`` is one worker per core, 192 of them on a big host; the committed file keeps it
    for GitHub CI and only the local copy a run reads says what this host can afford."""
    if not _AUTO.search(text):
        return text, None
    w = compute(cfg, files, source=source, cores=cores, holding_suite=holding_suite)
    return _AUTO.sub(f"-n {w.n}", text), w
