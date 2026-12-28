"""`ddflow` subcommand: schedule (alias jobs). What it does is `surfaces/commands/schedule.py`.

Registered by `cli.build_parser`."""

from __future__ import annotations

import argparse

from ...core import schedule_spec as SS
from ...core.cli_words import WHEN_FORM
from ..commands import cmd_schedule


def register(sub: argparse._SubParsersAction) -> None:
    """Add `schedule` (and its alias `jobs`) to ``sub``, the root `ddflow` subparsers."""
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
