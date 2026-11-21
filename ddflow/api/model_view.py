"""`ddflow model list` and `ddflow model resolve` (XA-model-resolve): what (harness, route, model)
means for a lane, and how sure each answer is.

Read-only, and no second registry: the facts come from the DRV-combine rule
(`services.combine.effective`) over the DRV-model-catalog data (`services.modelreg`, shipped rows
plus the git-ignored `.ddflow/local/models.toml`), the provider block from the lane endpoint
module (`services.lanes.endpoint`). An unverified fact is printed as unverified and never used as
if it were verified: the effective value of such a key reads `not verified` and the unverified
lead is shown beside it. A key is reported by variable NAME and whether it is set, never its
value; an endpoint address is never printed (the provider block example carries a placeholder).
Everything printed goes through the network redaction, as `model show` does.
"""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path
from typing import Any

from ..core import outcome as O
from ..core.redact import network_leaves, redact_network
from ..services import combine, facts, harnessreg, review_keys
from ..services import modelreg as MR
from ..services.lanes import endpoint as EP
from .model_cmds import LOCAL, _source

#: The keys `resolve` answers, in the order it prints them.
KEYS = (
    "window",
    "max_output",
    "tool_call",
    "streaming",
    "concurrency",
    "price_in",
    "price_out",
    "price_cache_read",
    "price_cache_write",
)
NOT_VERIFIED = "not verified"
_PLACEHOLDER_URL = "ROUTE-BASE-URL"


def _clean(text: str) -> str:
    return redact_network(text)


def _fmt(value: Any) -> str:
    return "-" if value is None else json.dumps(value) if isinstance(value, bool) else str(value)


def _route_endpoint(cat: MR.Catalog, route: str) -> dict[str, Any]:
    node = cat.route.get(route, {}).get("endpoint")
    v = node.get("v") if facts.is_fact(node) and node.get("s") != "none" else None
    return v if isinstance(v, dict) else {}


def _lead(layers: dict[str, Any], key: str) -> tuple[str, dict[str, Any]] | None:
    """The strongest catalog layer that states `key` at all (believable or not)."""
    for name, table in (
        ("route", layers["route"]["facts"]),
        ("model", layers["model"]["facts"]),
        ("family", layers["model"]["family_facts"]),
    ):
        node = table.get(key)
        if facts.is_fact(node) and node.get("s") != "none":
            return name, node
    return None


def _field(cat: MR.Catalog, layers: dict[str, Any], f: combine.Field) -> dict[str, Any]:
    node = f.fact
    lead = None
    if f.unknown:
        got = _lead(layers, f.key)
        if got is not None:
            lead = {"value": got[1].get("v"), "status": got[1].get("s"), "layer": got[0]}
            node = got[1]
    status = (node or {}).get("s") if node else NOT_VERIFIED
    return {
        "key": f.key,
        "value": None if f.unknown else f.value,
        "status": status or NOT_VERIFIED,
        "layer": f.source,
        "unknown": bool(f.unknown),
        "source": _source(cat, node.get("src")) if node else "",
        "date": (node or {}).get("d", "") if node else "",
        "reason": f.reason,
        "lead": lead,
    }


_PRICES = ("price_in", "price_out", "price_cache_read", "price_cache_write")


def _cost_class(rows: dict[str, dict[str, Any]]) -> str:
    """From every price the catalog states, never from the input price alone: a zero input price
    with an output price that is nonzero or not verified is not `free`."""
    known = {
        k: rows[k]["value"]
        for k in _PRICES
        if not rows[k]["unknown"] and isinstance(rows[k]["value"], (int, float))
    }
    missing = [k.removeprefix("price_") for k in _PRICES if k not in known]
    tail = f"; not verified: {', '.join(missing)}" if missing else ""
    if any(known.values()):
        got = ", ".join(f"{k.removeprefix('price_')} {v}" for k, v in known.items())
        return f"metered (USD per million tokens: {got}{tail})"
    if "price_in" in known and "price_out" in known:
        if missing:  # a price nobody verified may still be charged: say less than "free"
            return (
                f"free for input and output only (cache prices not verified: {', '.join(missing)})"
            )
        return "free (no per-token fee: self-hosted or a documented zero price)"
    return f"unknown (input and output prices are not both verified{tail})"


def _endpoint_info(cat: MR.Catalog, route: str) -> dict[str, Any]:
    """How far to trust the route's endpoint fact (its kind and default served model)."""
    node = cat.route.get(route, {}).get("endpoint")
    if not facts.is_fact(node):
        return {"status": NOT_VERIFIED, "source": "", "date": ""}
    return {
        "status": node.get("s"),
        "source": _source(cat, node.get("src")),
        "date": node.get("d", ""),
    }


def _key_state(ep: dict[str, Any]) -> dict[str, Any]:
    name = ep.get("api_key_env") if isinstance(ep.get("api_key_env"), str) else ""
    path = ep.get("api_key_file") if isinstance(ep.get("api_key_file"), str) else ""
    invalid = bool(name) and not EP._ENV_NAME.fullmatch(name)
    if invalid:  # a pasted value is a secret: never echo it, and never look it up as a variable
        name = ""
    got = review_keys.resolve_key(name, path)  # the value is never read out of `got`
    return {
        "env": name,
        "present": bool(got),
        "source": got.source,
        "needed": bool(name or path) or invalid,
        "invalid": invalid,
    }


def _fact_row(key: str, node: dict[str, Any]) -> dict[str, Any]:
    src = node.get("src", "")
    ver = f" ver {node['ver']}" if node.get("ver") else ""
    return {
        "key": key,
        "value": node.get("v"),
        "status": node.get("s"),
        "source": f"{src}{ver}",
        "date": node.get("d", ""),
    }


def _provider_block(
    cat: MR.Catalog, harness: str, route: str, model: str
) -> tuple[dict[str, Any], list[str]]:
    lay = EP.layout(harness)
    if lay is None:
        text = [
            f"  provider block: {harness} has no private provider block layout "
            "(it takes its model from its own configuration)"
        ]
        return {"harness": harness, "layout": "none"}, text
    rows = [_fact_row(k, n) for k, n in lay.items() if facts.is_fact(n)]
    custom = next((r for r in rows if r["key"] == "custom_provider"), None)
    out: dict[str, Any] = {
        "harness": harness,
        "layout": "private-home",
        "file": f"{lay['dir']}/{lay['file']}",
        "template": lay["template"],
        "schema": lay["schema"],
        "custom_provider": custom,
        "facts": rows,
        "example": "",
    }
    lines = [
        f"  provider block: {harness} reads it from <lane HOME>/{out['file']} (never the project)",
        *(
            f"    {r['key']} = {_fmt(r['value'])} {r['status']} src={r['source']} d={r['date']}"
            for r in rows
        ),
    ]
    ep = EP.resolve(cat, route, model, require_tools=False)
    if isinstance(ep, EP.Result):
        out["example_unavailable"] = ep.detail
        lines.append(f"    example: unavailable, {ep.detail}")
        return out, lines
    shape = EP.render(dataclasses.replace(ep, base_url=_PLACEHOLDER_URL), harness)
    if isinstance(shape, EP.Result):
        out["example_unavailable"] = shape.detail
        lines.append(f"    example: unavailable, {shape.detail}")
        return out, lines
    out["example"] = shape
    lines.append("    example (the key travels by variable name; the address stays local):")
    lines += ["      " + ln for ln in shape.splitlines()]
    return out, lines


def _harness_facts(harness: str) -> dict[str, Any]:
    lay = EP.layout(harness) or {}
    return {k: n for k, n in lay.items() if facts.is_fact(n)}


def _known_harness(repo: Path, harness: str) -> str:
    """ "" when `harness` is a descriptor id of this project, else the refusal."""
    try:
        ids = [h.id for h in harnessreg.load_in(Path(repo))]
    except harnessreg.DescriptorError as exc:
        return f"the project's harness descriptors do not load: {exc}"
    return "" if harness in ids else f"no harness {harness!r}; known: {', '.join(ids)}"


def _key_line(key: dict[str, Any]) -> str:
    if key["invalid"]:
        got = "; a key is available from the key file" if key["present"] else ""
        return f"  key: the route's api_key_env is not a variable name (not shown); fix it{got}"
    if not key["needed"]:
        return "  key: none named (a keyless endpoint)"
    label = f"${key['env']}" if key["env"] else "(a key file, no variable named)"
    if key["source"] == "file" and key["env"]:
        line = f"  key: {label} is not set; the key is read from the key file"
    elif key["source"] == "file":
        line = f"  key: {label}: present"
    else:
        line = f"  key: {label} is {'set, from the environment' if key['present'] else 'NOT set'}"
    line += " (the value is never shown)"
    if key["endpoint_status"] not in facts.READABLE:
        line += f"; the name comes from a route endpoint that is {key['endpoint_status']}"
    return line


def _field_line(r: dict[str, Any]) -> str:
    if not r["unknown"]:
        return (
            f"  {r['key']:<17} {_fmt(r['value'])} {r['status']} ({r['layer']}) "
            f"src={r['source']} d={r['date']}"
        )
    lead = r["lead"]
    tail = (
        f"unverified lead {_fmt(lead['value'])} ({lead['status']}, {lead['layer']}) "
        f"src={r['source']} d={r['date']}; not used"
        if lead
        else "no fact recorded"
    )
    return f"  {r['key']:<17} {NOT_VERIFIED}: {tail}"


def _refusal(repo: Path, cat: MR.Catalog, harness: str, route: str, served: str) -> str:
    """Why this combination cannot be resolved, or ""."""
    bad = _known_harness(repo, harness)
    if bad:
        return bad
    if route not in cat.route:
        return f"no route {route!r} in the catalog; known: {', '.join(cat.route)}"
    if not served:
        return f"route {route!r} names no served model: pass --model (see `ddflow model list`)"
    return ""


def model_resolve(repo: Path, harness: str, route: str, model: str = "") -> O.Outcome:
    harness, route, model = (harness or "").strip(), (route or "").strip(), (model or "").strip()
    if not harness or not route:
        return O.failed("model_resolve", "model resolve needs --harness and --route")
    cat = MR.load(local_dir=Path(repo) / LOCAL)
    ep_v = _route_endpoint(cat, route)
    served = model or (ep_v.get("model") if isinstance(ep_v.get("model"), str) else "")
    why = _refusal(repo, cat, harness, route, served)
    if why:
        return O.failed("model_resolve", why)
    res = MR.resolve(cat, served)
    layers = combine.model_layer(cat, served, route)
    eff = combine.effective(
        {"id": harness, "facts": _harness_facts(harness)}, served, route, catalog=cat, keys=KEYS
    )
    rows = [_field(cat, layers, eff.fields[k]) for k in KEYS]
    by_key = {r["key"]: r for r in rows}
    cost = _cost_class(by_key)
    endpoint = _endpoint_info(cat, route)
    key = {**_key_state(ep_v), "endpoint_status": endpoint["status"]}
    block, block_lines = _provider_block(cat, harness, route, served)
    rclass = cat.route[route].get("class", "")
    kind = ep_v.get("kind", "")
    lines = [
        f"{harness} + route {route} ({rclass or 'no class'}, {kind or 'no endpoint kind'}) "
        f"+ model {served}",
        f"  family {res.family}, vendor {res.vendor or '-'}, matched by {res.how}"
        + ("  [local route]" if f"route.{route}" in cat.local_ids else ""),
        f"  route endpoint (kind, default model): {endpoint['status']}"
        + (f" src={endpoint['source']} d={endpoint['date']}" if endpoint["source"] else ""),
        f"  cost class: {cost}",
    ]
    lines.append(_key_line(key))
    lines += [_field_line(r) for r in rows]
    lines += block_lines
    tc = by_key["tool_call"]
    return O.ok(
        "model_resolve",
        harness=harness,
        route=route,
        model=served,
        family=res.family,
        vendor=res.vendor,
        how=res.how,
        route_class=rclass,
        cost_class=cost,
        tool_call=tc["status"],
        key=key,
        endpoint=network_leaves(endpoint),
        fields=network_leaves(rows),
        provider_block=network_leaves(block),
        message=_clean("\n".join(lines)),
    )


def _route_row(cat: MR.Catalog, rid: str, row: dict[str, Any]) -> dict[str, Any]:
    v = _route_endpoint(cat, rid)
    served = v.get("model") if isinstance(v.get("model"), str) else ""
    return {
        "id": rid,
        "class": row.get("class", ""),
        "kind": v.get("kind", ""),
        "model": served,
        "family": MR.resolve(cat, served).family if served else "",
        "endpoint_status": _endpoint_info(cat, rid)["status"],
        "local": f"route.{rid}" in cat.local_ids,
    }


def _model_row(cat: MR.Catalog, mid: str, row: dict[str, Any]) -> dict[str, Any]:
    res = MR.resolve(cat, mid)
    out = {
        "id": mid,
        "family": res.family,
        "vendor": res.vendor,
        "local": f"model.{mid}" in cat.local_ids,
    }
    for key in ("window", "max_output", "price_in"):
        got = MR.read(cat, mid, key)
        out[key] = got.value
        out[key + "_status"] = got.fact["s"] if got.fact else NOT_VERIFIED
    return out


def _model_line(m: dict[str, Any]) -> str:
    return (
        f"  {m['id']:<24} {m['family']:<10} window {_fmt(m['window'])} ({m['window_status']}) "
        f"max_output {_fmt(m['max_output'])} ({m['max_output_status']})"
        + ("  [local]" if m["local"] else "")
    )


def _route_line(r: dict[str, Any]) -> str:
    return (
        f"  {r['id']:<16} {r['class'] or '-':<8} {r['kind'] or '-':<10} "
        f"model {r['model'] or '-'} ({r['endpoint_status']})" + ("  [local]" if r["local"] else "")
    )


def model_list(repo: Path, family: str = "") -> O.Outcome:
    family = (family or "").strip()
    cat = MR.load(local_dir=Path(repo) / LOCAL)
    if family and family not in cat.family:
        return O.failed(
            "model_list", f"no family {family!r}; known: {', '.join(sorted(cat.family))}"
        )
    models = [_model_row(cat, mid, row) for mid, row in cat.model.items()]
    routes = [_route_row(cat, rid, row) for rid, row in cat.route.items()]
    if family:
        models = [m for m in models if m["family"] == family]
        routes = [r for r in routes if r["family"] == family]
    lines = [f"models ({len(models)})" + (f" of family {family}" if family else "")]
    lines += [_model_line(m) for m in models]
    lines.append(f"routes ({len(routes)})")
    lines += [_route_line(r) for r in routes]
    return O.ok(
        "model_list",
        family=family,
        models=network_leaves(models),
        routes=network_leaves(routes),
        message=_clean("\n".join(lines)),
    )
