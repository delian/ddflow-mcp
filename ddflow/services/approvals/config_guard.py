"""Result-based guards for security-relevant config changes.

The typed-chat opt-in is written by no tool. The same result comparison protects settings
whose loosening needs the operator: weakening gate/workflow coverage, lease enforcement,
harness approval acceptance, operator-token enforcement, hook-command exemptions or what a merge
does on a red working branch (hold, then promiscuous, then warn, then allow)
(D-config-guard-answers-2026-11-30). Tightening stays free; an unknown direction counts as
loosening. The direction is judged on the values in force, so a key the file did not hold is
not unknown. The writer says whether this write is the operator's -- their own shell, or an
approval they answered (D-config-guard-operator-loosens-2026-12-01); this module reads no
identity."""

from __future__ import annotations

from dataclasses import asdict
from typing import Any

from ...config import RENAMED, Config
from .config_free import is_free

ON = "accept_chat_for_t3"
FORBID = "forbid_chat_for_t3"
_MISSING = object()

#: Settings whose own documentation says an agent may not change them without a person (the
#: operator's own shell or an approval they answered may). `merge.when_main_red` is not here:
#: it has a direction, judged by `_red_refusal`.
APPROVAL_SENSITIVE_KEYS = (
    "approvals.auto_approve_after_retries",
    "approvals.policy",
    "approvals.policy_max_uses",
    "approvals.policy_pin_recipes",
    "approvals.policy_unavailable_runs",
    "approvals.require_approval",
    "approvals.standing_verbs",
    "approvals.standing_window_s",
    "ci.full_suite_flaky_max",  # what counts as a green whole-suite run
    "merge.require_gates",
    "premerge.enabled",
)
#: `[approvals]` knobs judged by direction elsewhere (tightening stays free): every OTHER key of
#: the section, known or not, needs a person to change (D-skip-at-round-cap-default: a standing
#: rule ships on, so the section that scopes it is a person's).
_APPROVALS_DIRECTED = frozenset({"accept_harness", ON, FORBID})
FORBIDDEN_COMMANDS = "hooks.forbidden_commands"
#: Judged by direction below: changing one of them the tighter way needs nobody.
_DIRECTED = frozenset(
    {
        "gates.required", "gates.doc_globs", "gates.task_pipeline", "gates.phase_pipeline",
        "gates.doc_pipeline", "gates.promotion_pipeline", "gates.kind_pipelines",
        "enforce.commit_without_lease", "merge.when_main_red", "review.max_rounds",
        "approvals.accept_harness", "agent.require_operator_token", "hooks.allowed_commands",
        f"approvals.{ON}", f"approvals.{FORBID}",
    }
)  # fmt: skip
#: The fields of a `[gate.<id>]` table that say nothing about what the gate runs or how it is
#: judged. Every other one needs a person, one this version does not know included.
GATE_FREE = frozenset({"title", "description", "timeout_s"})
#: Tables that are no `[section]` and have a guard of their own: a reviewer counts only once a
#: person approves it (`reviewer_trust`); a macro is text an agent reads.
_OWN_GUARD = frozenset({"gate", "reviewer", "macro", "format"})
#: `merge.when_main_red`, loosest first.
_RED_RANK = {"allow": 0, "warn": 1, "promiscuous": 2, "hold": 3}


def _held(data: dict[str, Any], knob: str) -> bool:
    approvals = data.get("approvals")
    return isinstance(approvals, dict) and bool(approvals.get(knob))


def _value(data: dict[str, Any], section: str, knob: str):
    table = data.get(section)
    if not isinstance(table, dict):
        return _MISSING
    return table.get(knob, _MISSING)


def _refusal(key: str) -> str:
    return (
        f"loosening [{key}] needs the operator. Tightening it is allowed, but when the "
        "direction cannot be established the edit is refused. An agent asks with "
        f"`ddflow config {key} VALUE --approval request`."
    )


def _list_refusal(
    prev: dict[str, Any],
    now: dict[str, Any],
    section: str,
    knob: str,
    *,
    added_is_tightening: bool,
    empty_is_tightening: bool = False,
) -> str:
    before, after = _value(prev, section, knob), _value(now, section, knob)
    if before == after:
        return ""
    if (
        empty_is_tightening
        and isinstance(after, list)
        and all(isinstance(v, str) for v in after)
        and not after
    ):
        return ""
    if before is _MISSING or after is _MISSING:
        return _refusal(f"{section}.{knob}")
    if (
        not isinstance(before, list)
        or not isinstance(after, list)
        or not all(isinstance(v, str) for v in before)
        or not all(isinstance(v, str) for v in after)
    ):
        return _refusal(f"{section}.{knob}")
    old, new = set(before), set(after)
    loosens = not old <= new if added_is_tightening else not new <= old
    return _refusal(f"{section}.{knob}") if loosens else ""


def _pipeline_refusal(prev: dict[str, Any], now: dict[str, Any]) -> str:
    before, after = prev.get("gates"), now.get("gates")
    if not isinstance(before, dict) and not isinstance(after, dict):
        return ""
    old = before if isinstance(before, dict) else {}
    new = after if isinstance(after, dict) else {}
    pipeline_keys = (
        "task_pipeline",
        "phase_pipeline",
        "doc_pipeline",
        "promotion_pipeline",
    )
    for knob in pipeline_keys:
        if problem := _dropped_gate_refusal(old, new, knob, f"gates.{knob}"):
            return problem

    old_kinds = old.get("kind_pipelines")
    new_kinds = new.get("kind_pipelines")
    if old_kinds == new_kinds:
        return ""
    if not isinstance(old_kinds, dict) and not isinstance(new_kinds, dict):
        return _refusal("gates.kind_pipelines")
    old_map = old_kinds if isinstance(old_kinds, dict) else {}
    new_map = new_kinds if isinstance(new_kinds, dict) else {}
    for kind in sorted(set(old_map) | set(new_map)):
        if problem := _dropped_gate_refusal(old_map, new_map, kind, f"gates.kind_pipelines.{kind}"):
            return problem
    return ""


def _dropped_gate_refusal(prev: dict[str, Any], now: dict[str, Any], knob: str, key: str) -> str:
    before, after = prev.get(knob, _MISSING), now.get(knob, _MISSING)
    if before == after:
        return ""
    if (
        not isinstance(before, list)
        or not isinstance(after, list)
        or not all(isinstance(v, str) for v in before)
        or not all(isinstance(v, str) for v in after)
    ):
        return _refusal(key)  # the inherited value is unknown: it counts as loosening
    return "" if set(before) <= set(after) else _refusal(key)


def _mode_refusal(prev: dict[str, Any], now: dict[str, Any]) -> str:
    before = _value(prev, "enforce", "commit_without_lease")
    after = _value(now, "enforce", "commit_without_lease")
    if before == after:
        return ""
    if after == "block":
        return ""
    rank = {"off": 0, "warn": 1, "block": 2}
    if not isinstance(before, str) or not isinstance(after, str):
        return _refusal("enforce.commit_without_lease")
    if before not in rank or after not in rank:
        return _refusal("enforce.commit_without_lease")
    return _refusal("enforce.commit_without_lease") if rank[after] < rank[before] else ""


def _red_refusal(prev: dict[str, Any], now: dict[str, Any]) -> str:
    before = _value(prev, "merge", "when_main_red")
    after = _value(now, "merge", "when_main_red")
    if after in (before, "hold"):
        return ""
    known = all(isinstance(v, str) and v in _RED_RANK for v in (before, after))
    if known and _RED_RANK[after] > _RED_RANK[before]:
        return ""
    return _refusal("merge.when_main_red")


def _boolean_refusal(
    prev: dict[str, Any],
    now: dict[str, Any],
    section: str,
    knob: str,
    *,
    loosen_to: bool,
) -> str:
    before, after = _value(prev, section, knob), _value(now, section, knob)
    if before == after:
        return ""
    if isinstance(after, bool) and after is not loosen_to:
        return ""
    if not isinstance(before, bool) or not isinstance(after, bool):
        return _refusal(f"{section}.{knob}")
    return _refusal(f"{section}.{knob}") if after is loosen_to else ""


def _dotted(data: dict[str, Any], key: str) -> object:
    """What ``data`` says for ``key``, under its current name or an old one (a write moves an
    old key to the new one, which changes nothing)."""
    for name in (key, *(old for old, (new, _s, _r) in RENAMED.items() if new == key)):
        section, _, knob = name.partition(".")
        if (found := _value(data, section, knob)) is not _MISSING:
            return found
    return _MISSING


def _differs(a: object, b: object) -> bool:
    """Not the same value: ``1`` is not ``True`` here, as it is not in TOML."""
    return type(a) is not type(b) or a != b


def _gate_field(data: dict[str, Any], field: str) -> dict[str, object]:
    """``{gate id: value}`` of every `[gate.<id>]` table that sets ``field``."""
    gates = data.get("gate")
    if not isinstance(gates, dict):
        return {}
    return {
        gid: spec[field] for gid, spec in gates.items() if isinstance(spec, dict) and field in spec
    }


def _human_refusal(prev: dict[str, Any], now: dict[str, Any]) -> str:
    """A gate's `human` flag that goes away, or that the edit sets to anything but true, however
    the edit is spelled (a table value reached it past the by-name guards)."""
    was, human = _gate_field(prev, "human"), _gate_field(now, "human")
    lost = sorted(
        f"gate.{gid}.human"
        for gid in {*was, *human}
        if _differs(human.get(gid, _MISSING), was.get(gid, _MISSING))
        and human.get(gid) is not True
        and (gid in human or was[gid])
    )
    if not lost:
        return ""
    return (
        f"refusing to clear {', '.join(lost)}: whether a gate is a human checkpoint is the "
        "operator's decision. The operator edits the file that declares it."
    )


def _approvals_changed(prev: dict[str, Any], now: dict[str, Any]) -> list[str]:
    """Every other `[approvals]` key whose value differs (one not in
    `APPROVAL_SENSITIVE_KEYS` and not judged by direction), an unknown one too; a section that
    is not a table at all is a change of the whole section."""
    before, after = prev.get("approvals", _MISSING), now.get("approvals", _MISSING)
    if not _differs(before, after):
        return []
    if any(v is not _MISSING and not isinstance(v, dict) for v in (before, after)):
        return ["approvals"]
    old = before if isinstance(before, dict) else {}
    new = after if isinstance(after, dict) else {}
    listed = {k.partition(".")[2] for k in APPROVAL_SENSITIVE_KEYS if k.startswith("approvals.")}
    return [
        f"approvals.{k}"
        for k in sorted(set(old) | set(new))
        if k not in listed
        and k not in _APPROVALS_DIRECTED
        and _differs(old.get(k, _MISSING), new.get(k, _MISSING))
    ]


def _rounds_refusal(prev: dict[str, Any], now: dict[str, Any]) -> str:
    """`[review].max_rounds` lowered (D-skip-at-round-cap-default): the round-cap skip rule
    answers once the cap is reached, so a lower cap reaches it sooner. 0 is unlimited, the
    highest budget; a value whose direction cannot be told counts as lowering."""
    before, after = _value(prev, "review", "max_rounds"), _value(now, "review", "max_rounds")
    if not _differs(before, after):
        return ""

    def budget(v: object) -> float | None:
        if type(v) is not int or v < 0:
            return None
        return float("inf") if v == 0 else float(v)

    old, new = budget(before), budget(after)
    if old is not None and new is not None and new >= old:
        return ""
    return (
        "lowering [review.max_rounds] needs the operator: the standing round-cap skip rule "
        "answers once the cap is reached. Raising it is allowed; when the direction cannot be "
        "established the edit is refused. Re-run with `--approval request`, then spend the "
        "answered ID."
    )


def _protected_changes(
    prev: dict[str, Any], now: dict[str, Any], effective: tuple[dict, dict] | None
) -> list[str]:
    """The settings the edit changes that are not on the free list, a gate's fields included. A
    value written as it already stood in force (``effective``) is no change."""
    found = []
    for section in sorted({*prev, *now} - _OWN_GUARD):
        tables = [t if isinstance(t, dict) else {} for t in (prev.get(section), now.get(section))]
        for knob in sorted({*tables[0], *tables[1]}):
            key = f"{section}.{knob}"
            key = RENAMED[key][0] if key in RENAMED else key
            if (
                is_free(key)
                or key in _DIRECTED
                or not _differs(_dotted(prev, key), _dotted(now, key))
            ):
                continue
            if effective and not _differs(*(_dotted(side, key) for side in effective)):
                continue
            found.append(key)
    return found + _changed_gate_fields(prev, now, effective)


def _changed_gate_fields(
    prev: dict[str, Any], now: dict[str, Any], effective: tuple[dict, dict] | None
) -> list[str]:
    """`gate.<id>.<field>` for each field of a gate there was that the edit changes."""
    found: list[str] = []
    fields = {f for side in (prev, now) for f in _gate_fields(side)} - GATE_FREE - {"human"}
    known = _known_gates(prev, effective[0] if effective else {})
    for field in sorted(fields):
        was, is_now = _gate_field(prev, field), _gate_field(now, field)
        stood, stands = (_gate_field(side, field) for side in effective or ({}, {}))
        found += [
            f"gate.{gid}.{field}"
            for gid in sorted({*was, *is_now} & known)
            if _differs(was.get(gid, _MISSING), is_now.get(gid, _MISSING))
            and (gid not in stood or _differs(stood[gid], stands.get(gid, _MISSING)))
        ]
    return found


def _known_gates(prev: dict[str, Any], effective: dict[str, Any]) -> set[str]:
    """The gates there were before the edit: declared, or in a pipeline. The fields of a gate it
    ADDS loosen nothing (its command has its own check)."""
    declared = prev.get("gate")
    pipelines = (effective.get("gates"), asdict(Config().gates))
    listed = {
        gid
        for table in pipelines
        for knob, value in (table or {}).items()
        if knob.endswith("_pipeline") and isinstance(value, list)
        for gid in value
    }
    return listed | set(declared if isinstance(declared, dict) else ())


def _gate_fields(data: dict[str, Any]) -> set[str]:
    gates = data.get("gate")
    specs = gates.values() if isinstance(gates, dict) else ()
    return {field for spec in specs if isinstance(spec, dict) for field in spec}


def agent_problem(
    prev: dict[str, Any],
    now: dict[str, Any],
    effective: tuple[dict[str, Any], dict[str, Any]] | None = None,
) -> str:
    """Why an AGENT may not turn ``prev`` into ``now`` without a person's approval, or "".
    Judged on the parsed files, so no spelling of an edit walks past it."""
    if changed := [
        k for k in APPROVAL_SENSITIVE_KEYS if _differs(_dotted(prev, k), _dotted(now, k))
    ] + _approvals_changed(prev, now):
        return (
            f"refusing agent config edit of {', '.join(changed)}: these settings need a "
            "person's approval; re-run with `--approval request`, then spend the answered ID."
        )
    was, is_now = _gate_field(prev, "command"), _gate_field(now, "command")
    if gates := sorted(
        f"gate.{gid}.command"
        for gid in {*was, *is_now}
        if _differs(was.get(gid, _MISSING), is_now.get(gid, _MISSING))
    ):
        return (
            f"refusing agent gate command edit of {', '.join(gates)}: "
            "gate commands need a person's approval; re-run with `--approval request`, then "
            "spend the answered ID."
        )
    if _differs(_dotted(prev, FORBIDDEN_COMMANDS), _dotted(now, FORBIDDEN_COMMANDS)):
        return (
            f"refusing agent edit of {FORBIDDEN_COMMANDS}: weakening the command guard "
            "needs a person's approval; re-run with `--approval request`, then spend the "
            "answered ID."
        )
    if keys := _protected_changes(prev, now, effective):
        return (
            f"refusing agent config edit of {', '.join(keys)}: what ddflow runs, how a gate is "
            "judged and whether a guard holds need a person's approval; re-run with `--approval "
            "request`, then spend the answered ID."
        )
    return ""


def problem(
    prev: dict[str, Any],
    now: dict[str, Any],
    *,
    effective: tuple[dict[str, Any], dict[str, Any]] | None = None,
    operator: bool = False,
) -> str:
    """Why this edit may not be written, or "". ``prev``/``now`` are the written file's tables;
    ``effective`` the values in force before and after (None when they cannot be read, and
    then a key the file did not hold has no known direction). ``operator``: this write is
    theirs, so the loosening checks do not apply; the typed-chat toggles always do."""
    if _held(now, ON) and not _held(prev, ON):
        return (
            f"[approvals].{ON} lets a typed chat answer approve a tier-3 act: no tool writes it. "
            "The operator sets it by editing .ddflow/local/config.toml on the host (it counts "
            "only there). It cannot be enabled remotely the first time."
        )
    if _held(prev, FORBID) and not _held(now, FORBID):
        return (
            f"[approvals].{FORBID} only tightens: no tool lifts it. The operator edits the file "
            "that sets it."
        )
    if refused := _human_refusal(prev, now):
        return refused
    if operator:
        return ""
    return _loosening(*(effective or (prev, now))) or agent_problem(prev, now, effective)


def _loosening(prev: dict[str, Any], now: dict[str, Any]) -> str:
    return (
        _list_refusal(
            prev,
            now,
            "gates",
            "required",
            added_is_tightening=True,
        )
        or _pipeline_refusal(prev, now)
        or _list_refusal(
            prev,
            now,
            "gates",
            "doc_globs",
            added_is_tightening=False,
            empty_is_tightening=True,
        )
        or _mode_refusal(prev, now)
        or _red_refusal(prev, now)
        or _rounds_refusal(prev, now)
        or _boolean_refusal(
            prev,
            now,
            "approvals",
            "accept_harness",
            loosen_to=True,
        )
        or _boolean_refusal(
            prev,
            now,
            "agent",
            "require_operator_token",
            loosen_to=False,
        )
        or _list_refusal(
            prev,
            now,
            "hooks",
            "allowed_commands",
            added_is_tightening=False,
            empty_is_tightening=True,
        )
    )
