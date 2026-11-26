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
    broken = [e for e in errors if f"/{wid}.toml" in e] if wid and wid not in watches else []
    if broken:  # the file is there but cannot be loaded: could not run, not an unknown id
        return O.nothing(
            "watch.check",
            f"watch {wid!r} cannot be loaded: {'; '.join(broken)}",
            results=[],
            errors=errors,
        )
    if wid and wid not in watches:
        known = ", ".join(sorted(watches)) or "none"
        return O.failed("watch.check", f"no watch {wid!r} (known: {known})", errors=errors)
    todo = [watches[wid]] if wid else [w for _i, w in sorted(watches.items()) if w.enabled]
    if not todo:
        return O.nothing("watch.check", "no enabled watch to read", results=[], errors=errors)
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
    unread = [r.watch for r in done if r.state == "unavailable"]
    if not done:
        return O.nothing("watch.check", f"nothing was read: {stopped}", **data)
    if unread:  # could not run: exit 2, the observation is recorded and shown, never a success
        return O.nothing(
            "watch.check",
            f"{len(unread)} of {len(done)} watch(es) could not be read: {', '.join(unread)}",
            **data,
        )
    return O.ok("watch.check", **data)
