"""The completion report as text: each section of the data `services.report` collected becomes
the lines the template (`agent_report.md`) lays out. A section with nothing to say reads
``none``, never empty: a report that omits a heading hides whether it was checked."""

from __future__ import annotations

from typing import Any

from . import agent_brief as AB
from . import gates as G
from . import prompts as P
from . import report_closing as RC


def _bullets(lines: list[str]) -> str:
    return "\n".join(f"- {x}" for x in lines) if lines else "none"


def _open(rec: dict[str, Any]) -> str:
    return ", open" if rec["open"] else ", closed"


def _unlinked(rec: dict[str, Any]) -> str:
    """A filed record that no `--item` ties to the item: it is here by who filed it and when."""
    return "" if rec.get("linked", True) else ", not linked to the item"


def _review_clause(rr: dict[str, Any]) -> str:
    """The review-round clause of a gate line (DX-agent-final-report-rounds): rounds used of
    the cap, every forced round's reason, `passed on refutation`, and the note when a reviewer
    did not see the final commit. "" when the gate spent no review round."""
    if not rr:
        return ""
    cap = rr["max"]
    line = f", {rr['used']}/{cap} rounds" if cap else f", {rr['used']} round(s)"
    if rr["delta"]:
        line += f" ({rr['full']} full, {rr['delta']} delta)"
    if rr["forced"]:
        line += ", forced: " + "; ".join(rr["forced"])
    if rr["refutation"]:
        pof = rr["refutation"]
        line += (
            f", passed on refutation "
            f"({pof.get('refuted', 0)} refuted, {pof.get('confirmed', 0)} confirmed)"
        )
    if rr.get("missed_final"):
        line += (
            f", reviewer did not see the final commit"
            f" (reviewed {rr['reviewed_head'][:7]}, final {rr['missed_final'][:7]})"
        )
    return line


def _gate_line(g: dict[str, Any], most: int = 12) -> str:
    who = g["model"] or g["by"]
    line = f"{g['gate']}: {g['outcome']}{RC.last(g.get('history') or [])}"
    if g["model"] or g["reviewer"]:
        line += f" — reviewer {g['model'] or g['reviewer']} (family {g['family'] or 'unknown'})"
    elif who and g["outcome"] != "passed":
        line += f" — by {who}"
    if g.get("review_rounds"):
        line += _review_clause(g["review_rounds"])
    elif g["rounds"]:
        line += f", {g['rounds']} round(s)"
    t = g.get("triage")
    if t:
        line += f", {G.triage_line(t)}"
    if g.get("tests"):
        line += f", {g['tests']}"
    if g.get("covered_by"):
        line += f" ({g['covered_by']})"
    if g["reason"]:
        line += f" — {g['reason']}"
    if g.get("earlier_tree"):
        line += f" [ran on an earlier tree: {g['earlier_tree']}]"
    past = RC.earlier(g.get("history") or [], most)
    return f"{line}. {past[0].upper()}{past[1:]}" if past else line


def _tests(d: dict[str, Any], shown_files: int) -> str:
    lines = []
    for b in d["regression"]["bugs"]:
        status = b["verified"] or "no verification recorded"
        tests = ", ".join(b["tests"]) or "no test named"
        extra = f" ({b['reason']})" if b["reason"] else ""
        lines.append(f"{b['bug']}: {tests} — complete verified it: {status}{extra}")
    files = d["regression"]["test_files"]
    if files:
        shown = ", ".join(files[:shown_files])
        more = f" and {len(files) - shown_files} more" if len(files) > shown_files else ""
        lines.append(f"test files in the change: {shown}{more}")
    return _bullets(lines)


def variables(d: dict[str, Any], test_files: int = 12) -> dict[str, str]:
    """The template variables of a collected report, all strings."""
    ld, it = d["landing"], d["item"]
    more = ld["commits_total"] - len(ld["commits"])
    commits = ", ".join(ld["commits"]) + (f" (+{more} more)" if more > 0 and ld["commits"] else "")
    landing = (
        f"merged {ld['merge_sha'][:12]} into {ld['base'] or 'the base'}"
        if ld["merge_sha"]
        else "not merged"
    )
    if ld["branch_head"]:
        landing += f"; branch {ld['branch']} head {ld['branch_head'][:12]}"
    if commits:
        landing += f"; commits {commits}"
    if ld["completed_at"]:
        landing += f"; completed {ld['completed_at']} by {ld['completed_by'] or 'unknown'}"
    hand = [f"{g['gate']}: {g['note'] or 'no evidence text'}" for g in d["gates"] if g["by_hand"]]
    f = d["filed"]
    filed = [f"{b['id']} (bug{_open(b)}{_unlinked(b)}): {b['title']}" for b in f["bugs"]]
    filed += [f"{t['id']} (task{_open(t)}{_unlinked(t)}): {t['title']}" for t in f["tasks"]]
    filed += [f"{n['id']} ({n['kind']}{_unlinked(n)}): {n['title']}" for n in f.get("notes", [])]
    filed += [f"{m['id']} (bug, matched{_open(m)}): {m['title']}" for m in f.get("matched", [])]
    unknown = [RC.NOT_KNOWN, *filter(None, [f.get("refusals_unknown")])]
    return {
        "item": it["id"],
        "title": it["title"],
        "agent": it["agent"] or "unknown",
        "state": it["state"],
        "landing": landing,
        "tests": _tests(d, test_files),
        "gates": _bullets([_gate_line(g) for g in d["gates"]]),
        "by_hand": _bullets(hand),
        "overrides": _bullets(d["overrides"]),
        "filed": _bullets(filed),
        "follow_ups": _bullets(d["follow_ups"]),
        "not_done": _bullets([*(d["not_done"] or ["none recorded"]), *unknown]),
    }


def render(tmpl, d: dict[str, Any], test_files: int = 12) -> str:
    """The report: the template's sections in order, each rendered; none is dropped."""
    v = variables(d, test_files)
    parts = [P.render(body, **v).strip() for _name, body in AB.split(tmpl.text)]
    return "\n\n".join(p for p in parts if p) + "\n"
