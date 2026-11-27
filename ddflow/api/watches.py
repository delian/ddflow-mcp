"""`ddflow schedule watch list|check` (P-schedule.watch-surfaces): see and read the upstream-change watches.

The verbs live under `ddflow schedule`, beside `schedule trigger`, because a watch is a stage of the
schedule tick (`services.watches`); `ddflow watch` is the wait command (a job, a file, a pid, a gate) and
keeps its name. The MCP twin is the existing schedule action, `ddflow_task action=schedule
args=["watch", "list"|"check", ID?, "@dry_run=true"?]`: no new tool and no new action.

* `watch_list` reads only: the definitions, what each watch last saw (`State.watch_state`), its failures in
  a row and when this machine reads it next. Exit 2 when there is no watch; broken files are carried.
* `watch_check` reads one watch (or every enabled one) NOW, whatever its throttle, bounded by
  `[watch].max_per_tick`; `dry_run` says what it would read and writes nothing. Exit 0 when every read
  was made (baseline, unchanged, changed, or a dry run); exit 2 when a read could not be made
  (`unavailable`, recorded and shown) or the cap left nothing to read. The time is the Clock port's
  unless a caller names an instant.
"""

from __future__ import annotations

from pathlib import Path

from ..adapters.clock import DEFAULT as CLOCK
from ..core import outcome as O
from ..services import schedule_tick as ST
from ..services import watches as SW
from ._base import _load


def watch_list(repo: Path, *, agent: str = "") -> O.Outcome:
    """Every watch in `.ddflow/watches/`, by id, with what it last saw. Appends nothing."""
    _log, cfg, st = _load(repo, agent)
    watches, errors = SW.load(repo)
    rows = SW.rows(repo, st, watches, int(cfg.watch.min_interval_s))
    if not rows:
        return O.nothing("watch.list", "no watches", rows=[], count=0, errors=errors)
    return O.ok("watch.list", rows=rows, count=len(rows), errors=errors)


def _selected(wid: str, watches: dict, errors: list[str]) -> tuple[list, O.Outcome | None]:
    """The watches a check reads, or the outcome that refuses it: a named file that cannot be loaded is
    could-not-run (exit 2), an id with no file is a bad input (exit 1), no enabled watch is nothing."""
    if wid and wid not in watches:
        broken = [e for e in errors if f"/{wid}.toml" in e]
        if broken:
            why = f"watch {wid!r} cannot be loaded: {'; '.join(broken)}"
            return [], O.nothing("watch.check", why, results=[], errors=errors)
        known = ", ".join(sorted(watches)) or "none"
        return [], O.failed("watch.check", f"no watch {wid!r} (known: {known})", errors=errors)
    todo = [watches[wid]] if wid else [w for _i, w in sorted(watches.items()) if w.enabled]
    if not todo:
        return [], O.nothing("watch.check", "no enabled watch to read", results=[], errors=errors)
    return todo, None


def _verdict(done: list, data: dict) -> O.Outcome:
    """Exit 0 when every read was made; 2 when one could not be (recorded and shown) or none ran."""
    unread = [r.watch for r in done if r.state == "unavailable"]
    if not done:
        return O.nothing("watch.check", f"nothing was read: {data['stopped']}", **data)
    if unread:
        why = f"{len(unread)} of {len(done)} watch(es) could not be read: {', '.join(unread)}"
        return O.nothing("watch.check", why, **data)
    return O.ok("watch.check", **data)


def watch_check(
    repo: Path,
    wid: str = "",
    *,
    dry_run: bool = False,
    agent: str = "",
    now: float | None = None,
) -> O.Outcome:
    """Read ``wid`` (or every enabled watch) now and record what it saw; a change files its proposal."""
    log, cfg, _st = _load(repo, agent)
    watches, errors = SW.load(repo)
    todo, refusal = _selected(wid, watches, errors)
    if refusal is not None:
        return refusal
    at = CLOCK.wall() if now is None else now
    env = ST.TickEnv(repo, cfg, log, ST.AtClock(CLOCK, at), via="check", dry_run=dry_run)
    done, stopped = SW.check_now(env, todo, at)
    data = {
        "results": [r.__dict__ | {"line": r.line()} for r in done],
        "count": len(done),
        "stopped": stopped,
        "dry_run": dry_run,
        "errors": errors,
    }
    return _verdict(done, data)
