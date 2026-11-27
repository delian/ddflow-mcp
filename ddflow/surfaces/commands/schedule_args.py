"""`schedule <verb> ...` as ONE call, for the command line and the one MCP action (B-sched-author).

The CLI parser (`commands/schedule.py`) turns flags into a namespace of plain fields; the MCP action
(`declared/schedule.py`) turns its one `args` array (`verb [positionals] field=value @option=value`)
into the same fields; `run_verb` is the one function both call, so the two surfaces cannot drift: the
same validation, the same outcome. A definition is given as `field=value` pairs (JSON values, else
text): the time forms `at`, `in`, `every`, `cron`, `calendar` add a trigger, `every_days`,
`every_tasks`, `every_phases` set the cadence, `needs`, `scope`, `tags` take a comma list, and any
other name is a field of the definition (`title`, `tz`, `action`, `jitter`, `misfire` ...), checked by
the schema.
"""

from __future__ import annotations

import json
import math
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from ...adapters.toml import DEFAULT as TOML
from ...api import schedule as A
from ...api import schedule_author as SA
from ...api import schedule_tick as ST
from ...api import watches as AW
from ...core import clock
from ...core import outcome as O
from ...core import schedule_spec as SS
from ..declared.schedule_words import FLAGS, READ_VERBS, VERBS, WRITE_VERBS  # noqa: F401

#: The positional words each verb takes, in order (an MCP `args` array has no flags).
POSITIONALS: dict[str, tuple[str, ...]] = {
    "show": ("id",),
    "search": ("query",),
    "preview": ("form", "text"),
    "trigger": ("sub", "id"),
    "watch": ("sub", "id"),
    "add": ("id",),
    "edit": ("id",),
    "remove": ("id",),
    "enable": ("id",),
    "disable": ("id",),
    "pause": ("id",),
    "append": ("id", "field", "value"),
    "run": ("id",),
    "binding": ("sub",),
}
_CADENCE = ("every_days", "every_tasks", "every_phases")
_LISTS = {"needs": "needs", "scope": "scope_globs", "scope_globs": "scope_globs", "tags": "tags"}
#: Options whose value is TEXT the verb parses itself (a time spec): never decoded as JSON, so
#: `@until=null` reaches the grammar as the text "null" and is refused, not read as "not given".
_TEXT_OPTIONS = ("until",)
_OPTIONS = (
    "until",
    "reason",
    "dry_run",
    "allow_duplicate",
    "tag",
    "enabled",
    "all",
    "now",
    "count",
    "tz",
)


def jsonish(text: str) -> Any:
    """`3` -> 3, `true` -> True, `{"kind": "note"}` -> a dict, anything else stays text."""
    try:
        return json.loads(text)
    except (ValueError, TypeError):
        return text


def csv(text: str) -> list[str]:
    return [x.strip() for x in str(text).split(",") if x.strip()]


def spec_of(pairs: Iterable[tuple[str, str]], base: dict[str, Any] | None = None) -> dict[str, Any]:
    """The definition fields the `field=value` pairs give (over ``base``, a file's). Raises
    ValueError naming what cannot be read."""
    spec = dict(base or {})
    triggers = list(spec.get("triggers", []))
    for raw, value in pairs:
        key = raw.strip().replace("-", "_")
        if key in SS.FORMS:
            triggers.append({"kind": "time", key: str(value)})
        elif key in _CADENCE:
            n = jsonish(str(value))
            if isinstance(n, bool) or not isinstance(n, int | float) or not math.isfinite(n):
                raise ValueError(f"{key} takes a number, got {value!r}")
            spec["cadence"] = {key: n}
        elif key in _LISTS:
            spec[_LISTS[key]] = csv(value) if isinstance(value, str) else list(value)
        else:
            spec[key] = jsonish(value) if isinstance(value, str) else value
    if triggers:
        spec["triggers"] = triggers
    return spec


def load_file(path: str) -> dict[str, Any]:
    """A definition from a TOML or JSON file (the same text `.ddflow/schedules/<id>.toml` holds)."""
    p = Path(path)
    try:
        if p.suffix == ".json":
            return json.loads(p.read_bytes())
        return TOML.read(p)
    except (OSError, ValueError) as exc:  # tomllib.TOMLDecodeError is a ValueError
        raise ValueError(f"cannot read {path} as a job definition: {exc}") from None


def parse_items(items: Iterable[str]) -> tuple[list[str], list[tuple[str, str]], dict[str, Any]]:
    """The tokens of an MCP `args` array after the verb: (positional words, `field=value` pairs,
    `@option=value` options)."""
    words: list[str] = []
    pairs: list[tuple[str, str]] = []
    opts: dict[str, Any] = {}
    for item in items:
        text = str(item)
        if text.startswith("@") and "=" in text:
            key, _, value = text[1:].partition("=")
            name = key.strip().replace("-", "_")
            opts[name] = value if name in _TEXT_OPTIONS else jsonish(value)
        elif "=" in text and not text.startswith(("=", "{", "[", '"')):
            key, _, value = text.partition("=")
            if key.strip().replace("-", "_") in _OPTIONS:
                name = key.strip().replace("-", "_")
                opts[name] = value if name in _TEXT_OPTIONS else jsonish(value)
            else:
                pairs.append((key.strip(), value))
        else:
            words.append(text)
    return words, pairs, opts


def _condition_preview(items: list[str]) -> dict[str, Any]:
    """`preview when <condition...>`: a condition holds `=` and spaces (`facts.open_bugs >= 3`), so
    every token after `when` but an `@option=value` is the text, verbatim, never a field=value pair."""
    rest = items[1:]
    _w, _p, opts = parse_items(t for t in rest if t.startswith("@") and "=" in t)
    text = " ".join(t for t in rest if not (t.startswith("@") and "=" in t))
    return {"pairs": [], **opts, "form": items[0], "text": text}


def namespace(verb: str, items: Iterable[str]) -> dict[str, Any]:
    """The fields `run_verb` reads, from an MCP `args` array's tokens after the verb."""
    items = [str(i) for i in items]
    if verb == "preview" and items and items[0] == A.WHEN_FORM:
        return _condition_preview(items)
    items, field_pairs = _definition_pairs(verb, items)
    words, pairs, opts = parse_items(items)
    ns: dict[str, Any] = {"pairs": pairs + field_pairs, **opts}
    for name, word in zip(POSITIONALS.get(verb, ()), words, strict=False):
        ns[name] = word
    if len(words) > len(POSITIONALS.get(verb, ())) and verb == "append":
        ns["value"] = " ".join(words[2:])  # a trigger given as JSON may hold spaces
    return ns


def _at(ns: dict[str, Any]) -> tuple[float | None, str]:
    text = ns.get("now") or ""
    if not text:
        return None, ""
    got = clock.epoch(str(text), default=float("nan"))
    if math.isnan(got):
        return None, f"--now {text!r} is not an ISO timestamp"
    return got, ""


#: Words that are an OPTION of a read verb (`preview ... tz=`) and a definition FIELD of add/edit: on an
#: add or edit the MCP word is the same `field=value` PAIR the CLI's `--tz` gives, kept as the raw text, so
#: `tz=` empties the zone and `tz=null` is refused by the schema, exactly as the CLI (B5380d7a672).
_DEFINITION_OPTIONS = ("tz",)
_WRITES_A_DEFINITION = ("add", "edit")


def _definition_pairs(verb: str, items: list[str]) -> tuple[list[str], list[tuple[str, str]]]:
    """For add/edit: the `tz=` / `@tz=` words as pairs (raw text), and the other words."""
    if verb not in _WRITES_A_DEFINITION:
        return items, []
    rest: list[str] = []
    pairs: list[tuple[str, str]] = []
    for item in items:
        key, sep, value = item.removeprefix("@").partition("=")
        if sep and key.strip().replace("-", "_") in _DEFINITION_OPTIONS:
            pairs.append((key.strip().replace("-", "_"), value))
        else:
            rest.append(item)
    return rest, pairs


def _body(ns: dict[str, Any]) -> dict[str, Any]:
    base = load_file(ns["from_file"]) if ns.get("from_file") else None
    return spec_of(ns.get("pairs", []), base)


def _need(ns: dict[str, Any], *names: str) -> str:
    return next((f"{n} is required" for n in names if not ns.get(n)), "")


def run_verb(repo: Path, verb: str, ns: dict[str, Any], *, agent: str, via_mcp: bool) -> O.Outcome:
    """Run one `schedule` verb. Returns an Outcome; never raises for bad input (a failed outcome)."""
    kind = f"schedule.{verb}"
    try:
        return _run(repo, verb, ns, agent, via_mcp)
    except ValueError as exc:
        return O.failed(kind, str(exc))


def _list(repo, ns, agent, via_mcp):
    return A.schedule_list(
        repo, tag=ns.get("tag") or "", enabled_only=bool(ns.get("enabled")), agent=agent
    )


def _show(repo, ns, agent, via_mcp):
    return A.schedule_show(repo, ns["id"], agent=agent)


def _search(repo, ns, agent, via_mcp):
    return A.schedule_search(repo, ns.get("query") or "", agent=agent)


def _due(repo, ns, agent, via_mcp):
    at, bad = _at(ns)
    if bad:
        return O.failed("schedule.due", bad)
    return A.schedule_due(
        repo, now=at, show_all=bool(ns.get("due_all") or ns.get("all")), agent=agent
    )


def _preview(repo, ns, agent, via_mcp):
    if missing := _need(ns, "form", "text"):
        return O.failed("schedule.preview", f"preview: {missing}")
    return A.schedule_preview(
        ns["form"], ns["text"], tz=ns.get("tz") or "", count=int(ns.get("count") or 5)
    )


def _tick(repo, ns, agent, via_mcp):
    at, bad = _at(ns)
    if bad:
        return O.failed("schedule.tick", bad)
    via = "mcp" if via_mcp else "cli"
    return ST.schedule_tick(repo, now=at, dry_run=bool(ns.get("dry_run")), via=via, agent=agent)


def _trigger(repo, ns, agent, via_mcp):
    sub = ns.get("sub") or "list"
    if sub == "show":
        return A.trigger_show(repo, ns.get("id") or "")
    if sub == "evaluate":
        return A.trigger_evaluate(
            repo, now=ns.get("now") or "", dry_run=bool(ns.get("dry_run")), agent=agent
        )
    return A.trigger_list(repo)


def _watch(repo, ns, agent, via_mcp):
    """`schedule watch list|check [ID] [--dry-run]`: under `schedule` because a watch is a tick stage;
    `ddflow watch` is the wait command."""
    at, bad = _at(ns)
    if bad:
        return O.failed("watch.check", bad)
    if (ns.get("sub") or "list") == "check":
        return AW.watch_check(
            repo, ns.get("id") or "", dry_run=bool(ns.get("dry_run")), agent=agent, now=at
        )
    return AW.watch_list(repo, agent=agent)


def _add(repo, ns, agent, via_mcp):
    return SA.job_add(
        repo,
        ns["id"],
        _body(ns),
        agent=agent,
        via_mcp=via_mcp,
        allow_duplicate=bool(ns.get("allow_duplicate")),
    )


def _edit(repo, ns, agent, via_mcp):
    fields = _body(ns)
    if not fields:
        return O.failed(
            "schedule.edit", "edit: name what to change (field=value, --set, --title ...)"
        )
    return SA.job_edit(repo, ns["id"], fields, agent=agent, via_mcp=via_mcp)


def _remove(repo, ns, agent, via_mcp):
    return SA.job_remove(repo, ns["id"], reason=ns.get("reason") or "", agent=agent)


def _switch(verb: str):
    def run(repo, ns, agent, via_mcp):
        why = ns.get("reason") or ("paused" if verb == "pause" else "")
        if (
            verb == "pause" and ns.get("until") is not None
        ):  # given, even empty: the grammar judges it
            return SA.pause(
                repo, ns["id"], until=str(ns["until"]), reason=why, agent=agent, via_mcp=via_mcp
            )
        return SA.set_enabled(
            repo, ns["id"], verb == "enable", reason=why, agent=agent, via_mcp=via_mcp
        )

    return run


def _append(repo, ns, agent, via_mcp):
    if missing := _need(ns, "field", "value"):
        return O.failed("schedule.append", f"append: {missing}")
    value: Any = ns["value"]
    if ns["field"] == "triggers":
        value = jsonish(value)
        if not isinstance(value, dict):
            raise ValueError(
                'a trigger is given as JSON, e.g. {"kind": "time", "cron": "0 9 * * *"}'
            )
    return SA.job_append(repo, ns["id"], ns["field"], value, agent=agent, via_mcp=via_mcp)


def _run_now(repo, ns, agent, via_mcp):
    return SA.run_now(repo, ns["id"], dry_run=bool(ns.get("dry_run")), agent=agent, via_mcp=via_mcp)


def _binding(repo, ns, agent, via_mcp):
    return SA.binding(repo, ns.get("sub") or "list", agent=agent)


_HANDLERS = {
    "list": _list,
    "show": _show,
    "search": _search,
    "due": _due,
    "preview": _preview,
    "tick": _tick,
    "trigger": _trigger,
    "watch": _watch,
    "add": _add,
    "edit": _edit,
    "remove": _remove,
    "enable": _switch("enable"),
    "disable": _switch("disable"),
    "pause": _switch("pause"),
    "append": _append,
    "run": _run_now,
    "binding": _binding,
}
#: The verbs that need the job's id.
_NEEDS_ID = ("show", "add", "edit", "remove", "enable", "disable", "pause", "append", "run")


def _run(repo: Path, verb: str, ns: dict[str, Any], agent: str, via_mcp: bool) -> O.Outcome:
    handler = _HANDLERS.get(verb)
    if handler is None:
        return O.failed(
            f"schedule.{verb}", f"unknown schedule verb {verb!r}: one of {', '.join(VERBS)}"
        )
    if verb in _NEEDS_ID and (missing := _need(ns, "id")):
        return O.failed(f"schedule.{verb}", f"{verb}: {missing}")
    return handler(repo, ns, agent, via_mcp)


def run_args(repo: Path, args: Iterable[str], *, agent: str) -> O.Outcome:
    """The MCP action: ``args`` = verb, then its positionals, `field=value` pairs, `@option=value`."""
    items = [str(a) for a in (args or [])]
    if not items:
        return O.failed("schedule", f"give a verb: one of {', '.join(VERBS)}")
    verb, rest = items[0], items[1:]
    if verb not in VERBS:
        return O.failed("schedule", f"unknown schedule verb {verb!r}: one of {', '.join(VERBS)}")
    return run_verb(repo, verb, namespace(verb, rest), agent=agent, via_mcp=True)
