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

from typing import Any

from ...config import RENAMED

#: The config sections the comparisons below read (and every `[gate.<id>]` table).
SECTIONS = ("gates", "enforce", "approvals", "agent", "hooks", "merge", "review", "premerge")

ON = "accept_chat_for_t3"
FORBID = "forbid_chat_for_t3"
UNIT_TESTS = "unit_tests"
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
        "direction cannot be established the edit is refused."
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
        if problem := _unit_tests_refusal(old, new, knob, f"gates.{knob}"):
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
        if problem := _unit_tests_refusal(old_map, new_map, kind, f"gates.kind_pipelines.{kind}"):
            return problem
    return ""


def _unit_tests_refusal(prev: dict[str, Any], now: dict[str, Any], knob: str, key: str) -> str:
    before, after = prev.get(knob, _MISSING), now.get(knob, _MISSING)
    if before == after:
        return ""
    if (
        not isinstance(before, list)
        or not isinstance(after, list)
        or not all(isinstance(v, str) for v in before)
        or not all(isinstance(v, str) for v in after)
    ):
        # Adding an explicit pipeline WITH unit_tests is clearly tightening. Otherwise
        # the inherited value is unknown and the direction counts as loosening.
        if before is _MISSING and isinstance(after, list) and UNIT_TESTS in after:
            return ""
        return _refusal(key)
    return _refusal(key) if UNIT_TESTS in before and UNIT_TESTS not in after else ""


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


def agent_problem(prev: dict[str, Any], now: dict[str, Any]) -> str:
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
    return _loosening(*(effective or (prev, now))) or agent_problem(prev, now)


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
