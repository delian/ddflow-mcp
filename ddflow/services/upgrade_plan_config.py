"""The config part of an upgrade plan (split out of `upgrade_plan.py`, r-small-files)."""

from __future__ import annotations

import json
from typing import Any

from ..config import Config
from . import upgrade_manifest as UM

AGENT = "agent"


OPERATOR = "needs operator confirmation"


NOTE = "note"


def _net(changes: list[UM.Change]) -> dict[str, tuple[str, UM.Change, Any, Any]]:
    """Per knob, what the releases since the baseline add up to: `(kind, last change, old,
    new)`. The FIRST change says whether the knob existed at the baseline (a change or a
    removal: it did, holding that `old`; an addition: it did not) and the LAST where it
    ended (removed, or holding that `new`). So added then changed is an addition with the
    last default, added then removed never reached the project, removed then added back is
    a changed default, and a knob changed back to what it was is no change."""
    chain: dict[str, list[UM.Change]] = {}
    for c in changes:
        if c.kind.startswith("knob_") and c.kind != "knob_semantics_changed":
            chain.setdefault(c.key, []).append(c)
    out: dict[str, tuple[str, UM.Change, Any, Any]] = {}
    for key, cs in chain.items():
        first, last = cs[0], cs[-1]
        existed = first.kind != "knob_added"
        if last.kind == "knob_removed":
            if existed:
                out[key] = ("knob_removed", last, first.old, None)
        elif not existed:
            out[key] = ("knob_added", last, None, last.new)
        elif first.old != last.new:
            out[key] = ("knob_changed", last, first.old, last.new)
    return out


def _short(value: Any, limit: int = 60) -> str:
    text = json.dumps(value, sort_keys=True)
    return text if len(text) <= limit else text[: limit - 3] + "..."


def _current(cfg: Config, key: str) -> Any:
    sec, _, knob = key.partition(".")
    try:
        return getattr(getattr(cfg, sec), knob)
    except AttributeError:
        return None


def config_items(changes: list[UM.Change], cfg: Config) -> list[dict[str, Any]]:
    """The knob changes that reach this project, judged against its config (see the module
    docstring). A knob added that the project already sets needs nothing and is left out."""
    items: list[dict[str, Any]] = []
    for key, (kind, c, old, new) in sorted(_net(changes).items()):
        source = cfg.sources.get(key, "default")
        if kind == "knob_removed":
            if (
                key not in cfg.unknown_knobs
                and f"[{key.partition('.')[0]}]" not in cfg.unknown_knobs
            ):
                continue  # the project never carried it
            # A removed knob is unknown to the schema, so it has no source; its being in
            # the config at all is what says someone wrote it.
            source = "config"
        operator_set = source != "default"
        if kind == "knob_added" and operator_set:
            continue
        item: dict[str, Any] = {
            "category": "config",
            "id": f"{kind}:{key}",
            "key": key,
            "change": kind,
            "old": old,
            "new": new,
            "set_by": "" if not operator_set else source,
            "why": c.why,
            "effect": c.effect,
            "action": OPERATOR
            if operator_set or (kind != "knob_added" and cfg.upgrade.config_changes == "operator")
            else (NOTE if kind == "knob_added" else AGENT),
        }
        if kind == "knob_added":
            item["summary"] = f"new knob {key} (default {_short(new)}): {c.why}".rstrip(": ")
        elif kind == "knob_changed":
            now = (
                f"; this project sets {_short(_current(cfg, key))} ({source})"
                if operator_set
                else ""
            )
            item["summary"] = f"default of {key} changed {_short(old)} -> {_short(new)}{now}" + (
                f": {c.effect}" if c.effect else ""
            )
        else:
            item["summary"] = f"knob {key} was removed; this project's config still sets it"
        item["fix"] = (
            f"ddflow upgrade --apply --confirm {key} --reason '<why>'"
            if operator_set
            else "ddflow upgrade --apply"
        )
        if kind == "knob_changed" and operator_set and not source.startswith("env"):
            # confirming keeps the project's value; adopting the new default is its own say
            item["fix"] += (
                f" (keeps this project's value; to adopt the new default: "
                f"ddflow config --set {key} {json.dumps(new)})"
            )
        items.append(item)
    items += _semantics_notes(changes)
    return items


def _semantics_notes(changes: list[UM.Change]) -> list[dict[str, Any]]:
    """A knob whose MEANING changed while its default did not (B4116990bbd): nothing to
    apply -- the default is unchanged -- but the operator must know the guidance now means
    something different than the number does."""
    return [
        {
            "category": "config",
            "id": f"knob_semantics_changed:{c.key}",
            "key": c.key,
            "change": c.kind,
            "summary": f"the meaning of {c.key} changed: {c.why}".rstrip(": "),
            "effect": c.effect,
            "action": NOTE,
            "fix": "",
        }
        for c in changes
        if c.kind == "knob_semantics_changed"
    ]
