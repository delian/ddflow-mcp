"""`ddflow schedule` -- manage scheduled jobs like everything else: list, show, search, due, preview,
add, edit, remove, enable, disable, pause, append, run, tick, trigger, watch, binding. `ddflow jobs` is the
same command under its other name.

The parser is built in `surfaces/parsers/schedule.py`. Every
verb runs through `schedule_args.run_verb`, the ONE call the MCP action (`ddflow_task action=schedule`)
makes too, so the surfaces cannot drift. `schedule tick` is the one entry an external timer calls
(SJ-tick).
"""

from __future__ import annotations

import sys
from typing import Any

from ...core import clock
from ...core.cli_words import WHEN_FORM
from ...core.outcome import FAIL
from ..context import Ctx
from ..render import emit_json
from .schedule_args import WRITE_VERBS, run_verb

_PAYLOADS = {"list": "rows", "search": "rows", "show": "", "due": "due", "preview": "next_fires"}


def _cadence(c: dict[str, Any]) -> str:
    if not c:
        return "-"
    key, n = next(iter(c.items()))
    return (
        f"{key.removeprefix('every_')}={n:g}"
        if isinstance(n, float)
        else f"{key.removeprefix('every_')}={n}"
    )


def _minute(iso: str) -> str:
    return clock.fmt_minute(iso) if iso else "-"


def _who(e: dict[str, Any]) -> str:
    """`<minute> by <who> (<what>)` of a creation or a change; the words alone when no time is known."""
    what = ", ".join([*(e.get("fields") or []), *([e["how"]] if e.get("how") else [])])
    if not e.get("at"):
        return what or "-"
    return f"{_minute(e['at'])} by {e.get('by') or '-'}" + (f" ({what})" if what else "")


def _span(seconds: float) -> str:
    """A duration a person reads at a glance: seconds up to two minutes, then minutes, then hours."""
    minute, hour = clock.AGE_UNITS["m"][0], clock.AGE_UNITS["h"][0]
    if seconds < 2 * minute:
        return f"{seconds:g}s"
    return clock.fmt_age(seconds, "m" if seconds < 2 * hour else "h", places=1)


def _fire(h: dict[str, Any]) -> str:
    """A fire in words: its outcome, who ran it and for how long; a claim's age against its limit."""
    text = f"{h.get('state', '')} by {h.get('by') or '-'}"
    if "age_s" in h:
        age, limit = (_span(h[k]) for k in ("age_s", "limit_s"))
        what = "running for" if h.get("running") else "no outcome after"
        return f"{text}, {what} {age} (limit {limit})"
    return text + (f", took {_span(h['took_s'])}" if "took_s" in h else "")


def _tail(o: dict[str, Any]) -> str:
    """The observed columns of a list line: last run, next run, how late, the failure streak, the pause."""
    if not o:
        return ""
    parts = [f"last {_minute(o.get('last_run', ''))}", f"next {_minute(o.get('next_run', ''))}"]
    if o.get("last_fire"):
        parts.append(_fire(o["last_fire"]))
    # a job in a file: a tick saw it, which says nothing about who wrote it
    for key, wrote, saw in (
        ("created", "made", "first seen"),
        ("changed", "changed", "new triggers first seen"),
    ):
        e = o.get(key) or {}
        if e.get("by"):
            parts.append(f"{saw if e.get('how') else wrote} by {e['by']}")
    if o.get("late_by_s"):
        parts.append(f"late {clock.fmt_age(o['late_by_s'], 'h', places=1)}")
    if o.get("failures_in_a_row"):
        parts.append(f"{o['failures_in_a_row']} failed")
    if o.get("paused"):
        parts.append("PAUSED")
    if o.get("paused_until"):
        parts.append(f"PAUSED until {_minute(o['paused_until'])}")
    return "  " + "  ".join(parts)


def _line(r: dict[str, Any]) -> str:
    off = "" if r.get("enabled", True) else "  (disabled)"
    title = f"  {r['title']}" if r.get("title") else ""
    head = f"{r['id']:<22} {_cadence(r.get('cadence') or {}):<12} {r.get('mode', ''):<6} [{r['source']}]"
    return f"{head}{title}{off}{_tail(r.get('observed') or {})}"


def _observed_lines(o: dict[str, Any]) -> list[str]:
    """The `show` block: where the job stands now and its bounded history (newest last)."""
    if not o:
        return []
    lines = [
        f"  created   {_who(o.get('created') or {})}",
        *([f"  changed   {_who(o['changed'])}"] if o.get("changed") else []),
        f"  state     {o.get('state', '')}",
        f"  last run  {o.get('last_run') or '-'}"
        + (f" by {o['last_run_by']}" if o.get("last_run_by") else ""),
        f"  next run  {o.get('next_run') or '-'}",
    ]
    if o.get("late_by_s"):
        lines.append(f"  late by   {clock.fmt_age(o['late_by_s'], 'h', places=1)}")
    lines.append(f"  failures in a row  {o.get('failures_in_a_row', 0)}")
    if o.get("paused_until"):
        lines.append(
            f"  PAUSED until {o['paused_until']} (resumes by itself; `ddflow schedule enable` ends it now)"
        )
    if o.get("paused"):
        lines.append(
            f"  PAUSED    {o.get('last_failure') or 'after repeated failures'} (edit the job to resume)"
        )
    elif o.get("last_failure"):
        lines.append(f"  last failure  {o['last_failure']}")
    history = o.get("history", [])
    if history:
        lines.append(f"  history   {len(history)} (newest last)")
        lines += [
            f"    {_minute(h.get('started') or h.get('at', ''))}  {_fire(h)}"
            f"  due {_minute(h.get('scheduled', ''))}  via {h.get('via') or '-'}"
            f"  {h.get('reason', '')}".rstrip()
            for h in history
        ]
    return lines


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
    if d.get("condition"):
        lines.append(f"  when      {d['condition']}")
    if d.get("condition_problem"):
        lines.append(f"  when does not compile: {d['condition_problem']} (it never fires)")
    if d.get("prompt"):
        lines.append(f"  prompt    {d['prompt']}")
    if d.get("budget"):
        lines.append("  budget    " + ", ".join(f"{k}={v}" for k, v in d["budget"].items()))
    for c in d.get("conflicts", []):
        lines.append(f"  not beside {c['id']}: {'; '.join(c['why'])}")
    runs = d.get("runs", [])
    lines.append(f"  runs      {len(runs)}" + (f", last {runs[-1].get('at', '')}" if runs else ""))
    lines += _observed_lines(d.get("observed") or {})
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


def _watch_text(sub: str, out) -> str:
    """What `schedule watch <sub>` prints: one line per read, or one line per watch."""
    d = out.data
    if sub == "check":
        lines = [r["line"] for r in d.get("results", [])]
        if d.get("stopped"):
            lines.append(f"stopped: {d['stopped']}")
        return "\n".join(lines) or out.reason
    lines = []
    for r in d.get("rows", []):
        seen = r["value"] if r["value"] is not None else "-"
        fails = f"  {r['failures']} unavailable in a row: {r['reason']}" if r["failures"] else ""
        off = "" if r["enabled"] else "  (disabled)"
        lines.append(
            f"{r['id']:<22} {r['source']:<40} last {seen}  next {r['next_read']}{off}{fails}"
        )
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


def _when_lines(w: dict[str, Any], lead: str = "") -> list[str]:
    """A condition as it was understood: its canonical text, the facts it reads, its size."""
    if not w:
        return []
    lines = [f"{lead}when: {w.get('canonical', '')}"]
    if w.get("facts"):
        lines.append(
            f"{lead}  reads {', '.join(w['facts'])} ({w.get('nodes', 0)} terms, depth {w.get('depth', 0)})"
        )
    if w.get("problem"):
        lines.append(f"{lead}  problem: {w['problem']}")
    return lines


def _preview_lines(data: dict[str, Any]) -> list[str]:
    """The fire times and warnings of a time spec, and the condition echo when the reply has one:
    every part the reply carries is printed, none hides another."""
    lines = _when_lines(data.get("when") or {})
    lines += [f"{r['local'] or '-':<28} {r['utc']}" for r in data.get("next_fires", [])]
    lines += [f"warning: {w}" for w in data.get("warnings", [])]
    return lines or ["no fire time ahead"]


def _tick_lines(data: dict[str, Any]) -> list[str]:
    lines = [
        f"{r['state']:<11} {r['job']}: {r['reason'] or r['key']}" for r in data.get("rows", [])
    ]
    lines += [f"{name}: {note}" for name, note in data.get("stages", {}).items() if note]
    if data.get("stopped"):
        lines.append(f"stopped: {data['stopped']}")
    lines += [f"problem: {n}" for n in data.get("notes", [])]
    return lines


def _write_lines(verb: str, out) -> list[str]:
    """What a changing verb prints: one line, the next fire times when there are any, the warnings."""
    d = out.data
    head = {
        "add": f"added {d.get('id')}"
        + (" (proposed: disabled until a person enables it)" if d.get("proposed") else ""),
        "edit": f"changed {d.get('id')}: {', '.join(d.get('changed', []))}",
        "enable": f"enabled {d.get('id')}",
        "disable": f"disabled {d.get('id')}",
        "pause": f"paused {d.get('id')}"
        + (f" until {d['paused_until']} (resumes by itself)" if d.get("paused_until") else ""),
        "remove": f"removed {d.get('id')}",
        "append": f"changed {d.get('id')}: {', '.join(d.get('changed', []))}",
    }.get(verb, "")
    lines = [head] if head else []
    if d.get("note"):
        lines.append(d["note"])
    lines += [f"  next: {r['local'] or '-':<28} {r['utc']}" for r in d.get("next_fires", [])]
    lines += _when_lines(d.get("when") or {}, "  ")
    lines += [f"warning: {w}" for w in d.get("warnings", [])]
    lines += [f"not beside {c['id']}: {'; '.join(c['why'])}" for c in d.get("conflicts", [])]
    lines += [f"{r['state']:<11} {r['job']}: {r['reason'] or r['key']}" for r in d.get("rows", [])]
    return lines or [out.reason]


def _json_field(verb: str, a) -> str:
    if verb == "preview" and getattr(a, "form", "") == WHEN_FORM:
        return (
            ""  # a condition echo is the whole reply, as MCP returns it (there are no fire times)
        )
    if verb == "due":
        return "jobs" if a.due_all else "due"
    if verb == "trigger":
        return "rows" if (a.trigger_cmd or "list") == "list" else ""
    if verb == "watch":
        return (
            ""  # the whole reply, as MCP returns it: `errors` (a broken file) and `stopped` matter
        )
    return _PAYLOADS.get(verb, "")


def _print(verb: str, out, a) -> None:
    if verb == "show":
        print(_show(out.data))
    elif verb == "preview":
        print("\n".join(_preview_lines(out.data)))
    elif verb == "due" and (out.data.get("due") or out.data.get("jobs")):
        print("\n".join(_due_lines(out.data)))
    elif verb == "tick":
        print("\n".join(_tick_lines(out.data)) or out.reason)
    elif verb == "trigger":
        print(_trigger_text(a.trigger_cmd or "list", out))
    elif verb == "watch":
        print(_watch_text(a.watch_cmd or "list", out))
    elif verb in WRITE_VERBS:
        print("\n".join(_write_lines(verb, out)))
    elif out.data.get("rows"):
        print("\n".join(_line(r) for r in out.data["rows"]))
    else:
        print(out.reason)


def cmd_schedule(a, c: Ctx) -> int:
    verb = a.schedule_cmd or "list"
    subs = {"trigger": getattr(a, "trigger_cmd", None), "watch": getattr(a, "watch_cmd", None)}
    ns = {**vars(a), "sub": subs[verb] if verb in subs else getattr(a, "sub", None)}
    out = run_verb(c.repo, verb, ns, agent=c.requested_agent, via_mcp=False)
    if out.exit == FAIL:
        print(out.reason, file=sys.stderr)
        return out.exit
    if c.json:
        emit_json(out.body(_json_field(verb, a)))
        return out.exit
    _print(verb, out, a)
    for e in out.data.get("errors", []):
        print(f"problem: {e}", file=sys.stderr)
    return out.exit
