"""`ddflow schedule` -- manage scheduled jobs like everything else: list, show, search, due, preview,
add, edit, remove, enable, disable, pause, append, run, tick, trigger, watch, binding. `ddflow jobs` is the
same command under its other name.

The parser is built here (`add_schedule_parser`) and mounted by `surfaces/parsers/schedule.py`. Every
verb runs through `schedule_args.run_verb`, the ONE call the MCP action (`ddflow_task action=schedule`)
makes too, so the surfaces cannot drift. `schedule tick` is the one entry an external timer calls
(SJ-tick).
"""

from __future__ import annotations

import argparse
import sys
from typing import Any

from ...api.schedule import WHEN_FORM
from ...core import clock
from ...core import schedule_spec as SS
from ...core.outcome import FAIL
from ..context import Ctx
from ..render import emit_json
from . import schedule_args as SX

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
        help="the next fire times of a time spec in its zone and UTC, with the grammar's warnings, "
        "or (form `when`) a condition as it is understood; writes nothing",
    )
    pv.add_argument(
        "form",
        choices=(*SS.FORMS, WHEN_FORM),
        help="at | in | every | cron | calendar, or when (a condition over facts)",
    )
    pv.add_argument(
        "text",
        help='the spec, e.g. "30 4 * * mon" or "monthly 3rd fri 09:00"; '
        'for when, e.g. "facts.main_red == false and facts.open_bugs >= 3"',
    )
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
    _add_authoring_verbs(verbs)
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
    # Under `schedule`, not `ddflow watch` (the wait command): a watch is a stage of the schedule tick.
    wa = verbs.add_parser(
        "watch",
        help="upstream-change watches (.ddflow/watches/): list, check (`ddflow watch` waits)",
    )
    wa_s = wa.add_subparsers(dest="watch_cmd")
    wa_s.add_parser("list", help="every watch: source, last value, failures in a row, next read")
    wa_ck = wa_s.add_parser(
        "check", help="read one watch (or every enabled one) now, whatever its throttle"
    )
    wa_ck.add_argument("id", nargs="?", default="", help="the watch (default: every enabled one)")
    wa_ck.add_argument(
        "--dry-run", action="store_true", help="say what it would read, write nothing"
    )
    wa.set_defaults(watch_cmd="list", id="", now="", dry_run=False)
    # `ddflow schedule` with no verb lists: its options need defaults on the group too.
    sc.set_defaults(
        fn=cmd_schedule, tag="", enabled=False, due_all=False, now="", tz="", count=5, pairs=[]
    )


class _Pair(argparse.Action):
    """A flag that adds one `field=value` pair to the definition (`--cron X` -> ("cron", X))."""

    def __call__(self, parser, ns, values, option_string=None):
        pairs = [*(getattr(ns, "pairs", None) or []), (self.const or self.dest, values)]
        ns.pairs = pairs


class _SetPair(argparse.Action):
    def __call__(self, parser, ns, values, option_string=None):
        key, sep, value = str(values).partition("=")
        if not sep or not key.strip():
            parser.error(f"--set takes field=value, got {values!r}")
        ns.pairs = [*(getattr(ns, "pairs", None) or []), (key.strip(), value)]


def _definition_flags(p) -> None:
    """The flags that say what a job is, shared by `add` and `edit` (anything else: `--set f=v`)."""
    g = p.add_argument_group("the definition (or --set field=value, --from-file FILE.toml|json)")
    for form, text in (
        ("at", 'once, at an instant: "2026-12-01T09:00 Europe/Sofia"'),
        ("in", 'once, after a duration from creation: "15m", "2h30m"'),
        ("every", 'every N units (m h d w), from an anchor: "3w from 2026-03-02 09:00"'),
        ("cron", 'five fields: "30 4 * * mon"'),
        ("calendar", 'daily|weekly|monthly|yearly atoms: "monthly 3rd fri 09:00"'),
    ):
        g.add_argument(
            f"--{form}", action=_Pair, const=form, metavar="SPEC", help=f"a trigger: {text}"
        )
    for key in ("every_days", "every_tasks", "every_phases"):
        g.add_argument(
            f"--{key.replace('_', '-')}", action=_Pair, const=key, metavar="N", help="the cadence"
        )
    for key, what in (
        ("title", "a short title"),
        ("tz", "IANA time zone of the calendar triggers (default: the machine's)"),
        ("action", 'what a firing does, as JSON: {"kind": "note", "text": "..."}'),
        ("needs", "comma list of job ids this one waits for"),
        ("scope", "comma list of globs a run may write"),
        ("tags", "comma list of tags"),
    ):
        g.add_argument(f"--{key}", action=_Pair, const=key, metavar="VALUE", help=what)
    g.add_argument("--set", action=_SetPair, metavar="FIELD=VALUE", help="any other field")
    g.add_argument("--from-file", default="", metavar="FILE", help="a TOML or JSON definition")


def _add_authoring_verbs(verbs) -> None:
    ad = verbs.add_parser(
        "add", help="add a job (an agent's starts disabled); refused: a used id, an identical twin"
    )
    ad.add_argument("id")
    _definition_flags(ad)
    ad.add_argument(
        "--allow-duplicate", action="store_true", help="add it though an identical job exists"
    )
    ed = verbs.add_parser(
        "edit", help="change fields of a job defined in the log (validated first)"
    )
    ed.add_argument("id")
    _definition_flags(ed)
    rm = verbs.add_parser("remove", help="remove a job (kept in the log, with the reason)")
    rm.add_argument("id")
    rm.add_argument("--reason", default="", help="why (required)")
    en = verbs.add_parser("enable", help="switch a job on (a person's act)")
    en.add_argument("id")
    for name, what in (
        ("disable", "switch a job off"),
        (
            "pause",
            "disable it with a reason; with --until, hold it until an instant and resume by itself",
        ),
    ):
        p = verbs.add_parser(name, help=what)
        p.add_argument("id")
        p.add_argument("--reason", default="", help="why, kept with the change")
        if name == "pause":
            p.add_argument(
                "--until",
                default=None,
                help="an instant (2026-12-01T09:00Z) or a duration (2h, 3d): the job stays enabled, "
                "skips its occurrences until then and resumes by itself",
            )
    ap = verbs.add_parser(
        "append", help="add ONE entry to a list field: triggers, needs, tags, scope_globs"
    )
    ap.add_argument("id")
    ap.add_argument("field", choices=("triggers", "needs", "tags", "scope_globs"))
    ap.add_argument("value", help="the entry (a trigger as JSON)")
    ru = verbs.add_parser(
        "run", help="run ONE job now, due or not (--dry-run: say what would happen)"
    )
    ru.add_argument("id")
    ru.add_argument("--dry-run", action="store_true", help="decide and say, write nothing")
    bi = verbs.add_parser(
        "binding",
        help="bindings (moment -> action), the same verbs as jobs: arrives with SJ-moments",
    )
    bi.add_argument("sub", nargs="?", default="list", help="the binding verb")
    bi.add_argument("rest", nargs="*", help="its arguments")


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
    elif verb in SX.WRITE_VERBS:
        print("\n".join(_write_lines(verb, out)))
    elif out.data.get("rows"):
        print("\n".join(_line(r) for r in out.data["rows"]))
    else:
        print(out.reason)


def cmd_schedule(a, c: Ctx) -> int:
    verb = a.schedule_cmd or "list"
    subs = {"trigger": getattr(a, "trigger_cmd", None), "watch": getattr(a, "watch_cmd", None)}
    ns = {**vars(a), "sub": subs[verb] if verb in subs else getattr(a, "sub", None)}
    out = SX.run_verb(c.repo, verb, ns, agent=c.requested_agent, via_mcp=False)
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
