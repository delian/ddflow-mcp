"""The tool surfaces the eval compares, and how a model's call on each is resolved to a member."""

from __future__ import annotations

import json
from typing import Any

from ddflow.surfaces.registry import properties_schema
from ddflow.surfaces.tools import TOOLS, families, family_schema
from ddflow.surfaces.tools.rare import RARE_TOOLS

SURFACES = ("flat", "families", "families_hint")


def _function(name: str, description: str, parameters: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": "function",
        "function": {"name": name, "description": description, "parameters": parameters},
    }


def flat_tools() -> list[dict[str, Any]]:
    """Every tool as the flat `tools/list` serves it."""
    return [
        _function(t, TOOLS[t]["description"], properties_schema(family_schema.member_props(t)))
        for t in sorted(TOOLS)
    ]


def family_tools() -> list[dict[str, Any]]:
    """The 9 hot singles and the 15 families."""
    singles = [
        _function(t, TOOLS[t]["description"], properties_schema(family_schema.member_props(t)))
        for t in families.HOT_SINGLES
    ]
    fams = [
        _function(e["name"], e["description"], e["inputSchema"])
        for e in family_schema.family_listing()
    ]
    return sorted(singles + fams, key=lambda f: f["function"]["name"])


def hinted_family_tools() -> list[dict[str, Any]]:
    """The family surface with each argument saying which actions take it, and the action
    property saying what each action requires -- the variant that tests whether the union's
    noise is what costs accuracy."""
    out = []
    for fn in family_tools():
        name = fn["function"]["name"]
        fam = families.FAMILIES.get(name)
        if fam is None or fam.single:
            out.append(fn)
            continue
        params = json.loads(json.dumps(fn["function"]["parameters"]))
        used: dict[str, list[str]] = {}
        owners: dict[str, set[str]] = {}
        needs = []
        for act, tool in fam.members.items():
            for arg in family_schema.member_props(tool):
                key = "op" if arg == "action" else arg
                used.setdefault(key, []).append(act)
                owners.setdefault(key, set()).add(tool)
            req = family_schema._requires(tool)  # already by the family's names (op)
            needs.append(f"{act}: {', '.join(req) if req else 'nothing'}")
        for arg, acts in used.items():
            if arg not in params["properties"]:
                # Only a rare tool's optional argument may be left out of the union
                # (`[mcp].rare_tools`); any other missing argument is a malformed family.
                assert arg != "op" and owners[arg] <= RARE_TOOLS, (
                    f"{name}: {arg} is missing from the union"
                )
                continue
            prop = params["properties"][arg]
            if len(acts) < len(fam.members):
                prop["description"] = f"[{','.join(acts)}] " + prop.get("description", "")
        params["properties"]["action"]["description"] = "Requires: " + "; ".join(needs)
        out.append(_function(name, fn["function"]["description"], params))
    return out


def tools_for(surface: str) -> list[dict[str, Any]]:
    if surface == "flat":
        return flat_tools()
    return hinted_family_tools() if surface == "families_hint" else family_tools()


def size(tools: list[dict[str, Any]]) -> int:
    """Compact bytes of the function definitions the model is shown."""
    return len(json.dumps(tools, separators=(",", ":")).encode())


def _member_problem(name: str, args: dict[str, Any]) -> str:
    """The server-side check of a call on member tool ``name``, against the family that serves
    it (the engine's own check is per family: an argument any action advertises is known)."""
    family = next(
        (f for f in families.FAMILIES.values() if name in f.actions().values()),
        families.Family(name, {name: name}, {}, True),
    )
    return family_schema._problem(family_schema.Routed(name, args, name), family)


def resolve(surface: str, name: str, args: dict[str, Any]) -> tuple[str, dict[str, Any], str]:
    """``(member tool, its arguments, an error)`` for a call on ``surface``.

    Both surfaces are held to the same server-side check of the member (`family_schema`'s
    required and unknown arguments): a flat call with a missing or invented argument is as
    invalid as a family one. Families: the engine's own `route`; a name that is a hot single
    or a self-named tool is itself, any other member name is not on this surface."""
    if surface == "flat":
        if name not in TOOLS:
            return "", args, f"unknown tool {name}"
        return name, args, _member_problem(name, args)
    routed = family_schema.route(name, args)
    if isinstance(routed, str):
        return "", args, routed
    if routed is not None:
        return routed.tool, routed.args, ""
    shown = {f["function"]["name"] for f in family_tools()}
    if name not in shown:
        return "", args, f"{name} is not on this surface"
    return name, args, _member_problem(name, args)
