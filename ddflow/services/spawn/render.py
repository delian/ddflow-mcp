"""The human text of a spawn plan (the JSON form is `Plan.to_dict`)."""

from __future__ import annotations

from typing import Any


def _cut(text: str, limit: int) -> str:
    if limit <= 0:
        return ""
    if len(text) <= limit:
        return text
    kept = text[:limit].rstrip()
    return kept + f" ... [{len(text) - len(kept)} more]"


def refusals(plan: dict[str, Any]) -> str:
    """One line per refusal, each with the exact next call."""
    return "\n".join(
        f"refused {r['code']}: {r['reason']}\n  next: {r['next']}" for r in plan["refused"]
    )


def _claim_line(cl: dict[str, Any]) -> str:
    return f"claim first ({cl['by']}): {' '.join(cl['argv'])}"


def _instruct_lines(plan: dict[str, Any], brief_chars: int) -> list[str]:
    """What the caller does: the argv (and files to write), the run call, the native call or the
    brief."""
    lines: list[str] = []
    ins, act = plan["instruct"], plan["agent_action"]
    if act:
        if plan["claim"]:  # the caller claims BEFORE the argv: it creates the argv's cwd
            lines.append(_claim_line(plan["claim"]))
        lines += [
            f"write first: {f['path']} (the {f['holds']})"
            for f in act.get("files", [])
            if not f["written"]
        ]
        lines += [
            "run this (nothing has been started):",
            f"  argv: {ins['shell_form']}",
            f"  cwd:  {act['cwd']}",
            f"  with: {act['run_with']}",
            f"  expect: {act['expect']}",
        ]
        if fail := act.get("on_launch_failure"):
            lines.append(f"  if it never starts: {' '.join(fail['argv'])}")
    elif ins.get("spawn_run"):
        c = ins["spawn_run"]
        lines += [
            "make this call (supervised; it claims the item and returns the lane id):",
            f"  {' '.join(c['argv'])}",
            f"  MCP: {c['mcp']['tool']} {c['mcp']['arguments']}",
        ]
    elif ins.get("native_call"):
        c = ins["native_call"]
        lines += [f"make this call from your session: {c['tool']}"]
        lines += [
            f"  {k}: {v!r}"
            for k, v in c["arguments"].items()
            if k != c.get("message_arg", "prompt")
        ]
    elif ins.get("manual_brief"):
        lines += ["give the worker this brief:", _cut(ins["manual_brief"], brief_chars)]
    return lines


def text(plan: dict[str, Any], brief_chars: int = 4000) -> str:
    """The plan for a person or an agent reading text: route, what to run, caps, what is unknown."""
    head = f"spawn plan: {plan['worker']} worker"
    if plan["master"]:
        head += f" for a {plan['master']} caller"
    lines = [head + (f", route {plan['route']}, mode {plan['mode']}" if plan["route"] else "")]
    if plan["refused"]:
        lines.append(refusals(plan))
    ins = plan["instruct"]
    lines += _instruct_lines(plan, brief_chars)
    if plan["claim"] and not plan["agent_action"]:
        lines.append(_claim_line(plan["claim"]))
    if plan["record"]:
        c = plan["record"]["call"]
        lines.append(
            f"then record the result (agent_reported): {c['tool']} "
            f'action={c["arguments"]["action"]} text="{c["arguments"]["text"]}"'
        )
    if plan["launch"]:
        lines.append(f"ddflow could launch it here: {' '.join(plan['launch']['argv'][:4])} ...")
    run = plan["run"]
    lines.append(f"run ({'available' if run['available'] else 'not available'}): {run['reason']}")
    c = plan["caps"]
    lines.append(
        f"caps: children {c['max_children']}, depth {c['depth']}/{c['max_depth']}, "
        f"budget {'none' if c['budget_usd'] is None else c['budget_usd']} "
        f"(ceiling {'none' if c['budget_ceiling_usd'] is None else format(c['budget_ceiling_usd'], 'g')} USD)"
    )
    if identity := plan["identity"]:
        lines.append(f"identity: DDFLOW_AGENT={identity['agent']}")
    lines += [f"note: {n}" for n in plan["notes"]]
    lines += [f"unverified: {u['fact']} ({u['why']})" for u in plan["unverified"]]
    manual = bool(ins.get("manual_brief"))
    if not manual and plan["brief"] and (shown := _cut(plan["brief"], brief_chars)):
        lines += ["brief:", shown]
    return "\n".join(lines)
