"""`ddflow schedule list|show|search|due` and `schedule trigger list|show|evaluate` -- the
human surface for `api.schedule`; `ddflow jobs` is the same command under its other name.

The parser is built here (`add_schedule_parser`) and mounted by `surfaces/parsers/schedule.py`;
the authoring verbs and the MCP action come with the job-authoring work. `schedule tick` is the one
entry an external timer calls (SJ-tick).
"""

from __future__ import annotations

import math
import sys
from typing import Any

from ...api import schedule as A
from ...api import schedule_tick as ST
from ...core import clock
from ...core import schedule_spec as SS
from ...core.outcome import FAIL
from ..context import Ctx
from ..render import emit_json

_PAYLOADS = {"list": "rows", "search": "rows", "show": "", "due": "due", "preview": "next_fires"}


def add_schedule_parser(sub) -> None:
    # `jobs` is the operator's word for it (D-scheduler-answers); `ddflow job` (singular) runs
    # DETACHED one-off commands and is a different command.
    sc = sub.add_parser(
        "schedule",
        aliases=["jobs"],
        help="recurring jobs and triggers (alias `ddflow jobs`): list, show, search, due; "
        "`ddflow job run` is the detached one-off runner",
    )
    verbs = sc.add_subparsers(dest="schedule_cmd")
    ls = verbs.add_parser("list", help="every job, merged from the log, files and [cadence]")
    ls.add_argument("--tag", default="", help="only jobs carrying this tag")
    ls.add_argument("--enabled", action="store_true", help="only enabled jobs")
    du = verbs.add_parser(
        "due",
        help="what is due now: jobs (calendar, task and phase counters, needs, missed policy, jitter) and the other periodic passes",
    )
    du.add_argument(
        "--all",
        action="store_true",
        dest="due_all",
        help="also the jobs that are not due, with why (waiting, skipped, disabled, already ran, next due)",
    )
    du.add_argument("--now", default="", help="ISO timestamp to judge at (default: now)")
    pv = verbs.add_parser(
        "preview",
        help="the next fire times of a time spec in its zone and UTC, with the grammar's warnings; writes nothing",
    )
    pv.add_argument("form", choices=SS.FORMS, help="at | in | every | cron | calendar")
    pv.add_argument("text", help='the spec, e.g. "30 4 * * mon" or "monthly 3rd fri 09:00"')
    pv.add_argument("--tz", default="", help="IANA zone (default: the machine's)")
    pv.add_argument("--count", type=int, default=5, help="how many fire times (1-50)")
    sh = verbs.add_parser("show", help="one job: definition, source, needs, conflicts, runs")
    sh.add_argument("id")
    se = verbs.add_parser("search", help="jobs matching every word of the query")
    se.add_argument("query")
    tk = verbs.add_parser(
        "tick",
        help="one bounded tick now: claim and run what is due, record skips, evaluate triggers "
        "(for an external cron or systemd timer; nothing runs between ddflow calls otherwise)",
    )
    tk.add_argument("--now", default="", help="ISO timestamp to judge at (default: now)")
    tk.add_argument("--dry-run", action="store_true", help="decide and say, write nothing")
    tr = verbs.add_parser("trigger", help="event triggers: list, show, evaluate")
    tr_s = tr.add_subparsers(dest="trigger_cmd")
    tr_s.add_parser("list", help="every trigger in .ddflow/triggers/")
    tr_show = tr_s.add_parser("show", help="one trigger: definition, fires, open, suppressions")
    tr_show.add_argument("id")
    tr_ev = tr_s.add_parser(
        "evaluate", help="evaluate every trigger now: fire (file items) or record why not"
    )
    tr_ev.add_argument("--now", default="", help="ISO timestamp to evaluate at (default: now)")
    tr_ev.add_argument("--dry-run", action="store_true", help="decide, write nothing")
    tr.set_defaults(trigger_cmd="list", now="", dry_run=False)
    # `ddflow schedule` with no verb lists: its options need defaults on the group too.
    sc.set_defaults(fn=cmd_schedule, tag="", enabled=False, due_all=False, now="", tz="", count=5)


def _cadence(c: dict[str, Any]) -> str:
    if not c:
        return "-"
    key, n = next(iter(c.items()))
    return (
        f"{key.removeprefix('every_')}={n:g}"
        if isinstance(n, float)
        else f"{key.removeprefix('every_')}={n}"
    )


def _line(r: dict[str, Any]) -> str:
    off = "" if r.get("enabled", True) else "  (disabled)"
    title = f"  {r['title']}" if r.get("title") else ""
    return f"{r['id']:<22} {_cadence(r.get('cadence') or {}):<12} {r.get('mode', ''):<6} [{r['source']}]{title}{off}"


def _show(d: dict[str, Any]) -> str:
    lines = [f"{d['id']}  {d.get('title') or ''}".rstrip(), f"  source    {d['source']}"]
    if d.get("shadows"):
        lines.append(f"  shadows   {', '.join(d['shadows'])}")
    lines += [
        f"  cadence   {_cadence(d.get('cadence') or {})}   mode {d.get('mode')}   missed "
        f"{d.get('missed')}   jitter {d.get('jitter')}m   "
        f"{'enabled' if d.get('enabled') else 'disabled'}",
    ]
    for label, key in (
        ("needs", "needs"),
        ("needed by", "needed_by"),
        ("scope", "scope_globs"),
        ("tags", "tags"),
    ):
        if d.get(key):
            lines.append(f"  {label:<9} {', '.join(d[key])}")
    if d.get("concurrency_group"):
        lines.append(f"  group     {d['concurrency_group']}")
    if d.get("prompt"):
        lines.append(f"  prompt    {d['prompt']}")
    if d.get("budget"):
        lines.append("  budget    " + ", ".join(f"{k}={v}" for k, v in d["budget"].items()))
    for c in d.get("conflicts", []):
        lines.append(f"  not beside {c['id']}: {'; '.join(c['why'])}")
    runs = d.get("runs", [])
    lines.append(f"  runs      {len(runs)}" + (f", last {runs[-1].get('at', '')}" if runs else ""))
    return "\n".join(lines)


def _decision(d: dict[str, Any]) -> str:
    key = f" [{d['key']}]" if d.get("key") else ""
    if d.get("fire"):
        return f"FIRED      {d['trigger']}{key}: filed {', '.join(d.get('items') or [])}"
    return f"suppressed {d['trigger']}{key}: {d['reason']} ({d['detail']})"


def _trigger_show(d: dict[str, Any]) -> str:
    lines = [
        f"{d['id']}  {d.get('title') or ''}\n  event {d['event']}  count {d['count']}"
        f"  window {d['window']}m  key {d['key'] or '-'}  job {d['action'].get('job')}"
        f"\n  {'enabled' if d['enabled'] else 'disabled'}  fires {d['fires']}"
        f"  open {', '.join(d['open']) or '-'}{'  HELD by its breaker' if d['held'] else ''}"
    ]
    lines += [
        f"  suppressed {x['at']} {x['key'] or '-'}: {x['reason']}" for x in d.get("suppressed", [])
    ]
    return "\n".join(lines)


def _trigger_text(verb: str, out) -> str:
    """What `schedule trigger <verb>` prints for a result: the decisions, the one trigger,
    or one line per trigger -- the outcome's own reason when there is nothing to list."""
    if verb == "show":
        return _trigger_show(out.data)
    if verb == "evaluate":
        lines = [_decision(d) for d in out.data.get("decisions", [])]
    else:
        lines = [
            f"{r['id']:<22} {r['event']:<20} {'on ' if r['enabled'] else 'off'} fires {r['fires']}"
            for r in out.data.get("rows", [])
        ]
    return "\n".join(lines) or out.reason


def _due_lines(data: dict[str, Any]) -> list[str]:
    lines = []
    for d in data.get("due", []):
        extra = f" [{d['reason']}]" if d.get("reason") else ""
        lines.append(
            f"DUE: {d['cadence']} -- {d['since']} {d['unit']} since last (every {d['every']}){extra}"
        )
    for d in data.get("jobs", []):
        if d["state"] != "due":
            lines.append(f"{d['state']:<11} {d['cadence']}: {d['reason']}")
    return lines


def _preview_lines(data: dict[str, Any]) -> list[str]:
    lines = [f"{r['local'] or '-':<28} {r['utc']}" for r in data.get("next_fires", [])]
    lines += [f"warning: {w}" for w in data.get("warnings", [])]
    return lines or ["no fire time ahead"]


def cmd_trigger(a, c: Ctx) -> int:
    verb = a.trigger_cmd or "list"
    if verb == "show":
        out = A.trigger_show(c.repo, a.id)
    elif verb == "evaluate":
        out = A.trigger_evaluate(c.repo, now=a.now, dry_run=a.dry_run)
    else:
        out = A.trigger_list(c.repo)
    if out.exit == FAIL:
        print(out.reason, file=sys.stderr)
        return out.exit
    if c.json:
        emit_json(out.body("rows" if verb == "list" else ""))
        return out.exit
    print(_trigger_text(verb, out))
    for e in out.data.get("errors", []):
        print(f"problem: {e}", file=sys.stderr)
    return out.exit


def _due(a, c: Ctx):
    """`schedule due`: the outcome, or None after saying `--now` is not a time."""
    at = clock.epoch(a.now, default=float("nan")) if a.now else None
    if at is not None and math.isnan(at):
        print(f"--now {a.now!r} is not an ISO timestamp", file=sys.stderr)
        return None
    return A.schedule_due(c.repo, now=at, show_all=a.due_all, agent=c.requested_agent)


def _outcome(verb: str, a, c: Ctx):
    if verb == "show":
        return A.schedule_show(c.repo, a.id)
    if verb == "search":
        return A.schedule_search(c.repo, a.query)
    if verb == "due":
        return _due(a, c)
    if verb == "preview":
        return A.schedule_preview(a.form, a.text, tz=a.tz, count=a.count)
    return A.schedule_list(c.repo, tag=a.tag, enabled_only=a.enabled)


def _print(verb: str, out) -> None:
    if verb == "show":
        print(_show(out.data))
    elif verb == "preview":
        print("\n".join(_preview_lines(out.data)))
    elif verb == "due" and (out.data.get("due") or out.data.get("jobs")):
        print("\n".join(_due_lines(out.data)))
    elif out.data.get("rows"):
        print("\n".join(_line(r) for r in out.data["rows"]))
    else:
        print(out.reason)


def _tick_lines(data: dict[str, Any]) -> list[str]:
    lines = [
        f"{r['state']:<11} {r['job']}: {r['reason'] or r['key']}" for r in data.get("rows", [])
    ]
    lines += [f"{name}: {note}" for name, note in data.get("stages", {}).items() if note]
    if data.get("stopped"):
        lines.append(f"stopped: {data['stopped']}")
    lines += [f"problem: {n}" for n in data.get("notes", [])]
    return lines


def cmd_tick(a, c: Ctx) -> int:
    at = clock.epoch(a.now, default=float("nan")) if a.now else None
    if at is not None and math.isnan(at):
        print(f"--now {a.now!r} is not an ISO timestamp", file=sys.stderr)
        return FAIL
    out = ST.schedule_tick(c.repo, now=at, dry_run=a.dry_run, via="cli", agent=c.requested_agent)
    if c.json:
        emit_json(out.body(""))
        return out.exit
    print("\n".join(_tick_lines(out.data)) or out.reason)
    return out.exit


def cmd_schedule(a, c: Ctx) -> int:
    verb = a.schedule_cmd or "list"
    if verb == "tick":
        return cmd_tick(a, c)
    if verb == "trigger":
        return cmd_trigger(a, c)
    out = _outcome(verb, a, c)
    if out is None:
        return FAIL
    if out.exit == FAIL:
        print(out.reason, file=sys.stderr)
        return out.exit
    if c.json:
        emit_json(out.body("jobs" if verb == "due" and a.due_all else _PAYLOADS[verb]))
        return out.exit
    _print(verb, out)
    for e in out.data.get("errors", []):
        print(f"problem: {e}", file=sys.stderr)
    return out.exit
