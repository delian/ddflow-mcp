"""The fields of a scheduled job beyond its cadence, and their validation (SJ-fields).

PURE: no I/O, no clock, no zone database. A time zone name is checked for its SHAPE here and for
its existence by `zone_ok`, which the service layer injects (`services/schedule_fields.py` reads
`zoneinfo`); the core never opens a file. Everything here is data in, `(typed value, errors)` out,
so it is the one place both the event log writer and the TOML loader get the same answer.

What a job may carry, in the operator's terms (decision D-schedule-semantics-2026-11-23):

* ``triggers`` -- a list of ``time`` (exactly one of ``at``/``in``/``every``/``cron``/``calendar``;
  the closed grammar of the text is SJ-time-spec's, only its shape and size are bound here),
  ``event`` (an event kind or moment, optionally matched, debounced, cooled down) and ``threshold``
  (a metric, an operator, a number) entries sharing one action and one policy;
* ``when`` -- a predicate tree over named facts (``all`` / ``any`` / ``not`` / a ``{fact, op, value}``
  leaf), or the stored text of a condition, ``{expr = "..."}``: DATA, never evaluated here. Its shape is
  bound here; whether it compiles against the registered facts is `when_check`'s answer, which the
  service layer injects (`services.jobwhen_grammar.check`, SJ-when-wiring), as it injects `zone_ok`;
* ``action`` -- what a firing does: ``file_item``, ``check``, ``command``, ``prompt``, ``notify``,
  ``bug`` or ``note``; a command is an argv LIST, never a shell line, and is read-only unless it says
  ``mutating`` (which only a person may set);
* ``tz``, ``on_gap`` (spring-forward: ``shift``), ``on_fold`` (fall-back: ``first``) -- the zone
  and the DST policy of a calendar trigger;
* ``misfire`` (``skip`` / ``run_once`` / ``coalesce``) with ``grace_s``, ``overlap`` (default
  ``skip``), ``jitter``, ``retry``, ``timeout_s``, ``expires_at`` and ``max_runs``;
* ``limits`` (runs per window, backoff, token and cost budget) and ``owner``.

What an author can NOT set, because it comes from where a definition lives or from a trust step:
``layer``, ``locked``, ``origin`` and ``definition_hash``. An agent cannot enable a job or mark a
command mutating: its definitions start disabled and a person enables them (SJ-job-security).

Every collection is bounded (the ``MAX_*`` constants) and every text has a length cap, so a
definition cannot grow without limit (r-bounded-everything); a refusal names the field.
"""

from __future__ import annotations

import math
import re
from collections.abc import Callable, Mapping
from typing import Any

from . import clock as CK
from . import fieldcheck as FC
from . import jobwhen as JW
from . import schedule_spec as SS
from .records import Schedule

#: Where a definition lives, from lowest precedence to highest (D-config-layer-order, D-user-highest-
#: precedence-2026-11-06): the packaged/`[cadence]` defaults, a company policy file, the user's own,
#: the project's, the machine-local layer, and a single lane's own.
LAYERS = ("default", "company", "user", "project", "local", "lane")
#: Who authored a definition: a person at a shell, or an agent (never allowed to enable or mutate).
AUTHORS = ("person", "agent")
#: Fields only a source or a trust step sets; an author who names one is refused.
DERIVED_FIELDS = ("layer", "locked", "origin", "definition_hash")
ORIGINS = ("", "policy", "project", "user", "agent")

TRIGGER_KINDS = ("time", "event", "threshold")
#: A time trigger names exactly one of these; the text is SJ-time-spec's grammar.
TIME_FORMS = ("at", "in", "every", "cron", "calendar")
OPS = ("<", "<=", "==", ">=", ">")
WHEN_OPS = (*OPS, "in")
ACTION_KINDS = ("file_item", "check", "command", "prompt", "notify", "bug", "note")
DELIVERIES = ("file_item", "steer", "lane")
ON_GAP = ("shift", "skip")
ON_FOLD = ("first", "last")
MISFIRE = ("", "skip", "run_once", "coalesce")
OVERLAP = ("skip", "queue_one", "replace", "allow")
LIMIT_KEYS = (
    "max_runs_per_window",
    "window_s",
    "backoff_base_s",
    "backoff_max_s",
    "budget_tokens",
    "budget_usd",
)

# -- the bounds (structural: the format's limits, not a workload setting) ----------------------------
MAX_TRIGGERS = 16
MAX_WHEN_DEPTH = 4
MAX_WHEN_NODES = 32
MAX_ARGV = 32
MAX_ARGV_ITEM = 500
MAX_SPEC = 120  #: a time spec, a template id, a metric or an event name
MAX_TEXT = 500
MAX_MATCH = 8
MAX_IN_LIST = 32
MAX_RETRY = 10
MAX_TIMEOUT_S = 86_400
MAX_GRACE_S = 604_800
MAX_WINDOW_S = 2_678_400
MAX_RUNS = 1_000_000
#: What `effective_grace_s` answers when a job sets none: a recurring job and a one-shot.
DEFAULT_GRACE_S = 3_600
ONE_SHOT_GRACE_S = 900

_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]*")
_OWNER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.@:-]{0,79}")  # at most 80 characters
_ZONE = re.compile(
    r"(?=.{1,64}\Z)[A-Za-z][A-Za-z0-9_+-]*(?:/[A-Za-z0-9_+-]+){0,2}"
)  # at most 64 characters
_UTC_INSTANT = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2})?(?:Z|\+00:00)")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")

#: The fields an author sets on a definition, in the order help and schema list them.
AUTHOR_FIELDS = (
    "triggers",
    "when",
    "action",
    "tz",
    "on_gap",
    "on_fold",
    "misfire",
    "grace_s",
    "overlap",
    "retry",
    "timeout_s",
    "expires_at",
    "max_runs",
    "limits",
    "owner",
)
ZoneOk = Callable[[str], bool]
#: A condition's definition-time problems against the registered facts (empty when it compiles).
WhenCheck = Callable[[Any], list[str]]
#: The stored form of a condition written as text, defined once in the grammar (`core.jobwhen`).
WHEN_EXPR = JW.EXPR_KEY


def _is_num(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _scalar(v: Any) -> bool:
    return isinstance(v, bool) or _is_num(v) or (isinstance(v, str) and len(v) <= MAX_TEXT)


def _name(what: str, v: Any, errors: list[str], *, cap: int = MAX_SPEC) -> str | None:
    if not isinstance(v, str) or not _ID.fullmatch(v) or len(v) > cap:
        errors.append(
            f"{what} must be letters, digits, '_', '.', ':' or '-' (at most {cap}), got {v!r}"
        )
        return None
    return v


def _text(what: str, v: Any, errors: list[str], *, cap: int = MAX_TEXT) -> str | None:
    if not isinstance(v, str) or not v.strip() or len(v) > cap or _CONTROL.search(v):
        errors.append(
            f"{what} must be a non-empty single-line text of at most {cap} characters, got {v!r:.60}"
        )
        return None
    return v.strip()


def _whole(what: str, v: Any, lo: int, hi: int, errors: list[str]) -> int | None:
    if not FC.is_int(v) or v < lo or v > hi:
        errors.append(f"{what} must be a whole number from {lo} to {hi}, got {v!r:.40}")
        return None
    return v


def _only(what: str, got: Mapping[str, Any], allowed: tuple[str, ...], errors: list[str]) -> None:
    for key in got:
        if key not in allowed:
            errors.append(f"{what}.{key} is not a field: one of {', '.join(allowed)}")


# -- triggers --------------------------------------------------------------------------------------


def _time_trigger(t: dict[str, Any], errors: list[str]) -> dict[str, Any]:
    forms = [k for k in TIME_FORMS if k in t]
    _only("trigger", t, ("kind", *TIME_FORMS), errors)
    if len(forms) != 1:
        errors.append(
            f"a time trigger names exactly one of {', '.join(TIME_FORMS)}, got {forms or 'none'}"
        )
        return {}
    form = forms[0]
    spec = _text(f"trigger.{form}", t[form], errors, cap=MAX_SPEC)
    if not spec:
        return {}
    try:
        SS.parse(
            form, spec
        )  # the closed grammar of SJ-time-spec: a spec outside it is refused here
    except SS.SpecError as exc:
        errors.append(f"trigger.{form} {spec!r}: {exc}")
        return {}
    return {"kind": "time", form: spec}


def _event_trigger(t: dict[str, Any], errors: list[str]) -> dict[str, Any]:
    _only("trigger", t, ("kind", "event", "match", "debounce_s", "cooldown_s"), errors)
    out: dict[str, Any] = {"kind": "event"}
    event = _name("trigger.event", t.get("event"), errors)
    if event is None:
        return {}
    out["event"] = event
    if "match" in t:
        m = t["match"]
        if (
            not isinstance(m, dict)
            or len(m) > MAX_MATCH
            or not all(isinstance(k, str) and _ID.fullmatch(k) and _scalar(v) for k, v in m.items())
        ):
            errors.append(
                f"trigger.match must be a table of at most {MAX_MATCH} name = scalar pairs, got {m!r:.60}"
            )
        else:
            out["match"] = dict(m)
    for key in ("debounce_s", "cooldown_s"):
        if (
            key in t
            and (n := _whole(f"trigger.{key}", t[key], 0, MAX_TIMEOUT_S, errors)) is not None
        ):
            out[key] = n
    return out


def _threshold_trigger(t: dict[str, Any], errors: list[str]) -> dict[str, Any]:
    _only("trigger", t, ("kind", "metric", "op", "value"), errors)
    metric = _name("trigger.metric", t.get("metric"), errors)
    if t.get("op") not in OPS:
        errors.append(f"trigger.op must be one of {', '.join(OPS)}, got {t.get('op')!r}")
        return {}
    if not _is_num(t.get("value")):
        errors.append(f"trigger.value must be a finite number, got {t.get('value')!r}")
        return {}
    return (
        {"kind": "threshold", "metric": metric, "op": t["op"], "value": t["value"]}
        if metric
        else {}
    )


_TRIGGER_CHECKS = {"time": _time_trigger, "event": _event_trigger, "threshold": _threshold_trigger}


def check_triggers(v: Any, errors: list[str]) -> list[dict[str, Any]]:
    if not isinstance(v, list):
        errors.append(f"triggers must be a list of tables, got {v!r:.60}")
        return []
    if len(v) > MAX_TRIGGERS:
        errors.append(f"triggers has at most {MAX_TRIGGERS} entries, got {len(v)}")
        return []
    out: list[dict[str, Any]] = []
    for t in v:
        if not isinstance(t, dict) or t.get("kind") not in TRIGGER_KINDS:
            errors.append(
                f"a trigger is a table whose kind is one of {', '.join(TRIGGER_KINDS)}, got {t!r:.60}"
            )
            continue
        clean = _TRIGGER_CHECKS[t["kind"]](t, errors)
        if clean:
            out.append(clean)
    return out


# -- when ------------------------------------------------------------------------------------------


def _when_leaf(node: dict[str, Any], errors: list[str]) -> dict[str, Any]:
    _only("when", node, ("fact", "op", "value"), errors)
    fact = _name("when.fact", node.get("fact"), errors)
    op = node.get("op")
    if op not in WHEN_OPS:
        errors.append(f"when.op must be one of {', '.join(WHEN_OPS)}, got {op!r}")
        return {}
    value = node.get("value")
    ok = (
        isinstance(value, list) and 0 < len(value) <= MAX_IN_LIST and all(_scalar(x) for x in value)
        if op == "in"
        else _scalar(value)
    )
    if not ok:
        errors.append(
            f"when.value must be a scalar (a list of up to {MAX_IN_LIST} for 'in'), got {value!r:.60}"
        )
        return {}
    return (
        {"fact": fact, "op": op, "value": list(value) if isinstance(value, list) else value}
        if fact
        else {}
    )


def _when_group(
    key: str, node: dict[str, Any], depth: int, budget: list[int], errors: list[str]
) -> dict[str, Any]:
    """An ``all`` / ``any`` / ``not`` node: its children checked, the node empty if any is bad."""
    if key == "not":
        inner = _when_node(node["not"], depth + 1, budget, errors)
        return {"not": inner} if inner else {}
    kids = node[key]
    if not isinstance(kids, list) or not kids or len(kids) > MAX_WHEN_NODES:
        errors.append(f"when.{key} is a non-empty list of at most {MAX_WHEN_NODES} nodes")
        return {}
    clean = [c for c in (_when_node(k, depth + 1, budget, errors) for k in kids) if c]
    return {key: clean} if len(clean) == len(kids) else {}


def _when_node(node: Any, depth: int, budget: list[int], errors: list[str]) -> dict[str, Any]:
    budget[0] -= 1
    if budget[0] < 0 or depth > MAX_WHEN_DEPTH:
        too_big = f"when is at most {MAX_WHEN_DEPTH} deep and {MAX_WHEN_NODES} nodes"
        if too_big not in errors:  # said once, not once per node visited after the limit
            errors.append(too_big)
        return {}
    if not isinstance(node, dict):
        errors.append(f"when is a table (all, any, not or a fact test), got {node!r:.60}")
        return {}
    if "fact" in node:
        return _when_leaf(node, errors)
    shapes = [k for k in ("all", "any", "not") if k in node]
    if len(shapes) != 1 or len(node) != 1:
        errors.append("a when node has exactly one of all, any, not (or a fact, op and value)")
        return {}
    return _when_group(shapes[0], node, depth, budget, errors)


def _when_expr(v: dict[str, Any], errors: list[str]) -> dict[str, Any]:
    """``{expr = "..."}``: one non-empty text within the grammar's source limit, nothing beside it."""
    text = v[WHEN_EXPR]
    if len(v) != 1 or not isinstance(text, str) or not text.strip() or len(text) > JW.MAX_SOURCE:
        errors.append(
            f"when.{WHEN_EXPR} is the only key of its table and a non-empty condition text of at most "
            f"{JW.MAX_SOURCE} characters, got {v!r:.60}"
        )
        return {}
    return {WHEN_EXPR: text}


def check_when(v: Any, errors: list[str], when_check: WhenCheck | None = None) -> dict[str, Any]:
    """A job's condition: the declarative table or the stored text. Its shape is checked here; with
    `when_check` (the service layer's compiler) also its facts, types and arguments -- a refusal names
    the column of the text or the path in the table."""
    if v in ({}, None):
        return {}
    if isinstance(v, dict) and WHEN_EXPR in v:
        clean = _when_expr(v, errors)
    else:
        clean = _when_node(v, 1, [MAX_WHEN_NODES], errors)
    if clean and when_check is not None:
        problems = when_check(clean)
        errors += [p if p.startswith("when") else f"when: {p}" for p in problems]
        if problems:
            return {}
    return clean


# -- action ----------------------------------------------------------------------------------------

#: kind -> (required keys, optional keys); every key is text unless `_ACTION_SPECIAL` says otherwise.
_ACTION_KEYS: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    "file_item": (("template",), ()),
    "check": (("argv",), ()),
    "command": (("argv",), ("mutating",)),
    "prompt": (("template",), ("delivery",)),
    "notify": (("text", "next_call"), ("dedupe_key",)),
    "bug": (("summary",), ("dedupe_key",)),
    "note": (("text",), ()),
}


def _argv(v: Any, errors: list[str]) -> list[str] | None:
    if not isinstance(v, list) or not v:
        errors.append(
            f"action.argv must be a non-empty list of strings (never a shell line), got {v!r:.60}"
        )
        return None
    if len(v) > MAX_ARGV:
        errors.append(f"action.argv has at most {MAX_ARGV} items, got {len(v)}")
        return None
    for item in v:
        if (
            not isinstance(item, str)
            or not item
            or len(item) > MAX_ARGV_ITEM
            or _CONTROL.search(item)
        ):
            errors.append(
                f"action.argv items are single-line strings of 1 to {MAX_ARGV_ITEM} characters, got {item!r:.60}"
            )
            return None
    if len(v) == 1 and re.search(r"\s", v[0]):
        errors.append(
            f"action.argv[0] {v[0]!r:.60} is a shell line: an argv names the program, then each argument"
        )
        return None
    return list(v)


def _optional_key(key: str, value: Any, out: dict[str, Any], errors: list[str]) -> None:
    """One optional action key, typed: mutating (a flag), delivery (a word) or a short text."""
    if key == "mutating":
        if isinstance(value, bool):
            out[key] = value
        else:
            errors.append(f"action.mutating must be true or false, got {value!r}")
    elif key == "delivery":
        if value in DELIVERIES:
            out[key] = value
        else:
            errors.append(f"action.delivery must be one of {', '.join(DELIVERIES)}, got {value!r}")
    elif (text := _text(f"action.{key}", value, errors)) is not None:
        out[key] = text


def check_action(v: Any, errors: list[str]) -> dict[str, Any]:
    if v in ({}, None):
        return {}
    if not isinstance(v, dict) or v.get("kind") not in ACTION_KINDS:
        errors.append(
            f"action.kind must be one of {', '.join(ACTION_KINDS)}, got {v.get('kind') if isinstance(v, dict) else v!r}"
        )
        return {}
    kind = v["kind"]
    required, optional = _ACTION_KEYS[kind]
    _only("action", v, ("kind", *required, *optional), errors)
    out: dict[str, Any] = {"kind": kind}
    for key in required:
        if key not in v:
            errors.append(f"a {kind} action needs {key}")
        elif key == "argv":
            if (argv := _argv(v[key], errors)) is not None:
                out["argv"] = argv
        elif (val := _text(f"action.{key}", v[key], errors)) is not None:
            out[key] = val
    for key in optional:
        if key in v:
            _optional_key(key, v[key], out, errors)
    if kind == "command":
        out.setdefault("mutating", False)  # read-only unless the definition says so
    if kind == "prompt":
        out.setdefault("delivery", "file_item")
    return out


# -- the scalar and small-table fields -------------------------------------------------------------


def check_tz(v: Any, errors: list[str], zone_ok: ZoneOk | None = None) -> str:
    """An IANA zone name (never only an offset). Its shape is checked here; whether it exists is
    `zone_ok`'s answer, when the service layer can give one."""
    if v == "":
        return ""
    if not isinstance(v, str) or not _ZONE.fullmatch(v):
        errors.append(
            f"tz must be an IANA zone name such as Europe/Sofia or UTC (never an offset), got {v!r:.40}"
        )
        return ""
    if zone_ok is not None and not zone_ok(v):
        errors.append(f"tz {v} is not a known time zone")
        return ""
    return v


def check_retry(v: Any, errors: list[str]) -> dict[str, int]:
    if not isinstance(v, dict):
        errors.append(f"retry must be a table with max, got {v!r:.40}")
        return {}
    _only("retry", v, ("max",), errors)
    if "max" in v and (n := _whole("retry.max", v["max"], 0, MAX_RETRY, errors)) is not None:
        return {"max": n}
    return {}


def check_expires_at(v: Any, errors: list[str]) -> str:
    """ "" or a UTC instant (``2027-01-01T00:00:00Z``): an offset other than UTC is refused, so a
    stored expiry is never ambiguous."""
    if v == "":
        return ""
    if not isinstance(v, str) or not _UTC_INSTANT.fullmatch(v):
        errors.append(
            f"expires_at must be a UTC instant like 2027-01-01T00:00:00Z (UTC only), got {v!r:.40}"
        )
        return ""
    try:
        CK.parse_ts(v)
    except ValueError:
        errors.append(f"expires_at {v!r:.40} is not a real date")
        return ""
    return v


def check_limits(v: Any, errors: list[str]) -> dict[str, Any]:
    if not isinstance(v, dict):
        errors.append(f"limits must be a table of {', '.join(LIMIT_KEYS)}, got {v!r:.40}")
        return {}
    _only("limits", v, LIMIT_KEYS, errors)
    out: dict[str, Any] = {}
    for key in ("max_runs_per_window", "backoff_base_s", "backoff_max_s", "budget_tokens"):
        if key in v and (n := _whole(f"limits.{key}", v[key], 0, MAX_RUNS, errors)) is not None:
            out[key] = n
    if (
        "window_s" in v
        and (n := _whole("limits.window_s", v["window_s"], 1, MAX_WINDOW_S, errors)) is not None
    ):
        out["window_s"] = n
    if "budget_usd" in v:
        if _is_num(v["budget_usd"]) and v["budget_usd"] >= 0:
            out["budget_usd"] = v["budget_usd"]
        else:
            errors.append(
                f"limits.budget_usd must be a number, 0 or more, got {v['budget_usd']!r:.20}"
            )
    if out.get("max_runs_per_window") and "window_s" not in out:
        errors.append("limits.max_runs_per_window needs limits.window_s (the window it counts in)")
    if out.get("backoff_max_s", 0) < out.get("backoff_base_s", 0):
        errors.append("limits.backoff_max_s must be at least limits.backoff_base_s")
    return out


def check_owner(v: Any, errors: list[str]) -> str:
    if v == "":
        return ""
    if not isinstance(v, str) or not _OWNER.fullmatch(v):
        errors.append(
            f"owner must be an agent or person id (letters, digits, '_', '.', '@', ':', '-'; at most 80), got {v!r:.40}"
        )
        return ""
    return v


#: The checkers of the fields `AUTHOR_FIELDS` names, except `tz` and `when`, which also take what the
#: service layer injects (`zone_ok`, `when_check`).
CHECKS: dict[str, FC.Check] = {
    "triggers": check_triggers,
    "action": check_action,
    "on_gap": FC.one_of("on_gap", ON_GAP),
    "on_fold": FC.one_of("on_fold", ON_FOLD),
    "misfire": FC.one_of("misfire", MISFIRE),
    "grace_s": FC.whole("grace_s", 0, MAX_GRACE_S),
    "overlap": FC.one_of("overlap", OVERLAP),
    "retry": check_retry,
    "timeout_s": FC.whole("timeout_s", 0, MAX_TIMEOUT_S),
    "expires_at": check_expires_at,
    "max_runs": FC.whole("max_runs", 0, MAX_RUNS),
    "limits": check_limits,
    "owner": check_owner,
}


def _has_trigger(spec: Mapping[str, Any]) -> bool:
    t = spec.get("triggers")
    return isinstance(t, list) and bool(t)


def _author_errors(spec: Mapping[str, Any], out: dict[str, Any], author: str) -> list[str]:
    """What an agent may not do: enable a job or make a command mutating."""
    errors: list[str] = []
    if author != "agent":
        return errors
    if spec.get("enabled") is True:
        errors.append(
            "an agent cannot enable a job: its definitions start disabled and a person enables them"
        )
    if (out.get("action") or {}).get("mutating") is True:
        errors.append(
            "an agent cannot define a mutating command: a person sets mutating, with approval"
        )
    return errors


def _definition_errors(
    spec: Mapping[str, Any], out: dict[str, Any], *, partial: bool, cadence_ok: bool
) -> list[str]:
    """What the new fields decide about the whole definition: a derived field named, nothing to fire
    it, a notify action with nobody to answer it."""
    errors = [
        f"{name} is derived from where a definition lives and cannot be set in one"
        for name in DERIVED_FIELDS
        if name in spec
    ]
    if not partial and not cadence_ok and "cadence" not in spec and not _has_trigger(spec):
        errors.append(
            "a job needs a cadence or a trigger: give cadence = one of every_days, every_tasks, every_phases, or triggers"
        )
    if (out.get("action") or {}).get("kind") == "notify" and not (
        out.get("owner") or spec.get("owner")
    ):
        errors.append(
            "a notify action needs an owner (who answers it) and a next_call (what they run): r-alert-owner-next-call"
        )
    return errors


def normalize(
    spec: Mapping[str, Any],
    *,
    partial: bool = False,
    author: str = "person",
    zone_ok: ZoneOk | None = None,
    cadence_ok: bool = False,
    when_check: WhenCheck | None = None,
) -> tuple[dict[str, Any], list[str]]:
    """The new fields of ``spec`` typed, and every problem with the whole definition that these
    fields decide: a derived field named, a cadence or trigger missing, a notify without owner
    or next call, what an agent may not do. ``partial`` is an update (only fields present are
    checked and nothing is required); ``cadence_ok`` says the caller already has a valid cadence.
    The legacy fields (cadence, needs, scope_globs ...) stay with `services.schedule`, which
    calls this and merges."""
    errors: list[str] = []
    out: dict[str, Any] = {
        name: check(spec[name], errors) for name, check in CHECKS.items() if name in spec
    }
    if "tz" in spec:
        out["tz"] = check_tz(spec["tz"], errors, zone_ok)
    if "when" in spec:
        out["when"] = check_when(spec["when"], errors, when_check)
    if author not in AUTHORS:
        errors.append(f"author must be one of {', '.join(AUTHORS)}, got {author!r}")
    errors += _definition_errors(spec, out, partial=partial, cadence_ok=cadence_ok)
    errors += _author_errors(spec, out, author)
    if author == "agent" and (not partial or "enabled" in spec):
        out["enabled"] = (
            False  # an agent's definition starts disabled (the legacy field it overrides)
        )
    return out, errors


# -- the defaults the due evaluator and the surfaces read ------------------------------------------


def layer_of_source(source: str) -> str:
    """Where a definition lives -> its layer. A recorded definition and a project file are the
    project's; the `[cadence]` mapping is the packaged default; a file under a policy directory is
    the company's and one under the user's config directory is the user's. Never set by an author."""
    if source == "cadence":
        return "default"
    if source.startswith("file:"):
        path = source[5:]
        if "/policy.d/" in path or path.startswith("/etc/ddflow/"):
            return "company"
        if "/.config/ddflow/" in path:
            return "user"
        if "/.ddflow/local/" in path:
            return "local"
    return "project"


def _is_one_shot(job: Schedule) -> bool:
    forms = [
        next((f for f in TIME_FORMS if f in t), "") for t in job.triggers if t.get("kind") == "time"
    ]
    return bool(forms) and all(f in ("at", "in") for f in forms) and len(job.triggers) == len(forms)


def effective_misfire(job: Schedule) -> str:
    """The misfire policy in force: the job's own, else by what it does (operator decision): a
    one-shot runs once when late, a command or check coalesces to one run, a prompt (a stale
    prompt acts on stale assumptions) and everything else skips."""
    if job.misfire:
        return job.misfire
    kind = (job.action or {}).get("kind", "")
    if _is_one_shot(job):
        return "run_once"
    if kind in ("command", "check"):
        return "coalesce"
    return "skip"


def effective_grace_s(job: Schedule) -> int:
    """How late a run may still start: the job's ``grace_s`` or the default (an hour; a one-shot 15 minutes)."""
    if job.grace_s:
        return job.grace_s
    return ONE_SHOT_GRACE_S if _is_one_shot(job) else DEFAULT_GRACE_S


def starts_clock(before: Schedule | None, after: Schedule) -> bool:
    """Whether writing ``after`` over ``before`` starts the job's clock, the instant `in` and an
    unanchored `every` count from: it is new, it is enabled, or its triggers change (operator,
    Q6e327cf321). Any other edit leaves the clock running."""
    if before is None or before.removed:
        return True
    return (after.enabled and not before.enabled) or before.triggers != after.triggers
