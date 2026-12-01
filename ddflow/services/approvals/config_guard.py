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

ON = "accept_chat_for_t3"
FORBID = "forbid_chat_for_t3"
UNIT_TESTS = "unit_tests"
_MISSING = object()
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
    return "" if operator else _loosening(*(effective or (prev, now)))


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
