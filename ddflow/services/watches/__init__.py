"""Upstream-change watches, run by the schedule tick (P-schedule.watch; D-companion-lifecycle-answers-2026-11-24).

A watch reads ONE value from a source (an http feed, a command's output, a file), compares it with the
last value it saw, and on a change files a PROPOSAL item with the evidence (old and new value, source,
time) through the one add path (`services.items.add_task`, its duplicate check). It never installs
anything. The pure rules are `core.watch`; the sources are `readers` (ports with fakes); the last
value is `watch.observed` in the log (it replays and merges) and the read throttle `state`.

* the first read only records a baseline: no change, no item;
* a source that cannot be read (host not allowed, timeout, error, an empty or non-JSON text, a value that
  is not a version under `compare = "newer"`) records `unavailable` and files nothing: never 'unchanged';
* one proposal per NEW VALUE (the item id carries the value's digest), so a replay, a second session
  or a value seen again files nothing twice;
* bounded: `[watch].timeout_s`, `max_bytes`, `max_value_chars`, `max_per_tick` reads per tick and a
  per-watch interval floor `min_interval_s`;
* it is the tick's `watch` stage (`schedule_tick.STAGES`): no daemon, no second scheduler.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ...core import clock
from ...core import watch as W
from ...core.model import State
from ...infra.log import EventLog
from .. import schedule_tick as ST
from ..items import TaskDraft, add_task
from ..logview import log_view
from ..tomldir import load_toml_dir
from . import readers as R
from . import state as WS

WATCHES_DIR = Path(".ddflow") / "watches"


def load(repo: Path) -> tuple[dict[str, W.Watch], list[str]]:
    """Every `.ddflow/watches/*.toml`, id = file name; a broken file is reported and left out."""
    loaded, errors = load_toml_dir(
        repo,
        WATCHES_DIR,
        W.build,
        lambda _: "its id differs from the file name; a watch file is <id>.toml",
    )
    return {wid: w for wid, w, _ in loaded}, errors


@dataclass
class Result:
    watch: str
    state: str  # baseline | unchanged | changed | unavailable | would-read
    detail: str = ""
    item: str = ""

    def line(self) -> str:
        return f"{self.state:<11} {self.watch}: {self.detail}" + (
            f" -> {self.item}" if self.item else ""
        )


def _decide(log: EventLog, w: W.Watch) -> Callable[[], State | None]:
    def decide() -> State | None:
        st = ST.read_state(log)
        return st

    return decide


def _observe(env: ST.TickEnv, w: W.Watch, got: tuple[str | None, str], now: float) -> Result:
    """Record what the read saw and, on a change, file the proposal: decided from the log as it is NOW
    (under the append lock), so two sessions that read the same new value file one item."""
    cfg = env.cfg
    value, why = got
    base: dict[str, Any] = {"watch": w.id, "now": now, "via": env.via, "source": w.target()}
    if value is None:
        env.log.append("watch.observed", w.id, {**base, "outcome": "unavailable", "reason": why})
        return Result(w.id, "unavailable", why)
    with log_view(), env.log.decide_then_append(_decide(env.log, w)) as st:
        if st is None:
            return Result(w.id, "unavailable", "the log holds what this ddflow cannot read")
        last = st.watch_state.get(w.id) or {}
        verdict = W.compare(last.get("value"), value, w.compare)
        cap = int(cfg.watch.max_value_chars)
        seen = {**base, "outcome": "ok", "value": W.clip(value, cap), "digest": W.digest_of(value)}
        if verdict.state == "unavailable":
            env.log.append(
                "watch.observed", w.id, {**base, "outcome": "unavailable", "reason": verdict.reason}
            )
            return Result(w.id, "unavailable", verdict.reason)
        if verdict.state == "same" and last.get("value") is not None:
            if last.get("failures"):  # recovered: clear the streak
                env.log.append(
                    "watch.observed",
                    w.id,
                    {**seen, "value": last["value"], "digest": last["digest"]},
                )
            return Result(w.id, "unchanged", W.clip(value, 60))
        env.log.append("watch.observed", w.id, seen)
        if last.get("value") is None:
            return Result(w.id, "baseline", W.clip(value, 60))
        prop = W.proposal_for(
            w,
            last["value"],
            value,
            W.clip(last["value"], cap),
            W.clip(value, cap),
            clock.iso_at(now),
        )
        if prop.id in st.items:
            return Result(w.id, "changed", "proposal already filed", prop.id)
        added = add_task(
            env.log,
            st,
            cfg,
            TaskDraft(
                prop.id, title=prop.title, body=prop.body, tags=prop.tags, parent=w.phase or None
            ),
            dedupe="an upstream-change proposal: one item per new value",
        )
        if not added.ok:
            return Result(w.id, "changed", f"the proposal was not filed: {added.problem}")
        return Result(
            w.id, "changed", f"{W.clip(last['value'], 40)} -> {W.clip(value, 40)}", prop.id
        )


def check(env: ST.TickEnv, w: W.Watch, now: float) -> Result:
    """Read one watch's source and observe it. Reads only when `env.dry_run` is false."""
    if env.dry_run:
        return Result(w.id, "would-read", w.target())
    reader = R.READERS.get(w.source["kind"])
    got = reader(w, env.cfg, env.repo, R.PORTS) if reader else R.Read(None, "no such source kind")
    if got.text is None:
        return _observe(env, w, (None, got.reason), now)
    value, why = W.extract(got.text, w.read)
    return _observe(env, w, (value, why), now)


def run(env: ST.TickEnv, now: float) -> list[Result]:
    """Every enabled watch that is due, at most `[watch].max_per_tick`, soonest-due first."""
    watches, _errors = load(env.repo)
    last = WS.checked(env.repo)
    floor = int(env.cfg.watch.min_interval_s)
    due = [
        w
        for wid, w in sorted(watches.items())
        if w.enabled and WS.is_due(last.get(wid), now, max(w.interval_s, floor))
    ]
    done: list[Result] = []
    for w in due[: int(env.cfg.watch.max_per_tick)]:
        done.append(check(env, w, now))
    if not env.dry_run and done:
        WS.mark(env.repo, [r.watch for r in done], now)
    return done


def check_now(env: ST.TickEnv, watches: list[W.Watch], now: float) -> tuple[list[Result], str]:
    """Read the given watches NOW, whatever their throttle (the explicit `schedule watch check`), at most
    `[watch].max_per_tick` of them; the throttle is then marked as for a tick. Returns the results and
    why the pass stopped early ("" when it read them all)."""
    cap = int(env.cfg.watch.max_per_tick)
    done = [check(env, w, now) for w in watches[:cap]]
    if not env.dry_run and done:
        WS.mark(env.repo, [r.watch for r in done], now)
    left = len(watches) - len(done)
    return done, (f"[watch].max_per_tick = {cap}: {left} watch(es) not read" if left else "")


def rows(repo: Path, st: State, watches: dict[str, W.Watch], floor: int) -> list[dict[str, Any]]:
    """What `schedule watch list` shows of each watch: its definition, what it last saw (the log), the
    failures in a row and when this machine reads it next (the local throttle)."""
    last_read = WS.checked(repo)
    out = []
    for wid, w in sorted(watches.items()):
        seen = st.watch_state.get(wid) or {}
        read_at = last_read.get(wid)
        out.append(
            {
                "id": wid,
                "source": w.target(),
                "read": w.read,
                "compare": w.compare,
                "interval_s": max(w.interval_s, floor),
                "enabled": w.enabled,
                "value": seen.get("value"),
                "failures": int(seen.get("failures", 0)),
                "reason": seen.get("reason", ""),
                "last_observed": seen.get("at", ""),
                "last_read": clock.iso_at(read_at) if read_at is not None else "",
                "next_read": clock.iso_at(read_at + max(w.interval_s, floor))
                if read_at is not None
                else "now",
            }
        )
    return out


def watch_stage(env: ST.TickEnv, rep: ST.TickReport) -> None:
    """The tick's `watch` stage: nothing on a project with no watch (one directory check)."""
    if not (Path(env.repo) / WATCHES_DIR).is_dir():
        return
    results = run(env, rep.now)
    if results:
        rep.stages["watch"] = "; ".join(r.line() for r in results)


ST.STAGES.register(watch_stage, "watch")
