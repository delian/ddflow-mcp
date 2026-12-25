"""Collectors for entries that are an open ask (OD-queue): a pending approval request or
question. The kind is chosen by the ask's verb through the source table, so a verb with its
own row (`gate.skip.failed_review` -> `gate_skip`) is not also reported as a generic approval.
"""

from __future__ import annotations

from shlex import quote
from typing import Any

from ..approvals import hints as HI
from ..approvals import sites as SITES
from ..ask import engine as E
from . import entry as N
from .sources import SOURCES

SAFE_DEFAULT = "deny (safe: nothing changes and the agent can ask again)"

#: ask verb -> source kind, from the table; any other verb is a plain 'approval'.
_KIND_OF_VERB = {v: s.kind for s in SOURCES for v in s.sites}


def kind_of(row: dict[str, Any]) -> str:
    if row.get("type") == "question":
        return "question"
    return _KIND_OF_VERB.get(row["verb"], "approval")


def _item_of(subject: str) -> str:
    """The item of a `cmd:<verb>:<item>:<target>` subject (colons and percents escaped)."""
    parts = subject.split(":")
    if len(parts) < 3 or parts[0] != "cmd":  # noqa: PLR2004 -- cmd, verb, item
        return ""
    return parts[2].replace("%3A", ":").replace("%25", "%")


def _question_default(row: dict[str, Any]) -> str:
    opts = [str(o) for o in row.get("options") or []]
    return f"one of: {', '.join(opts)}" if opts else "answer in your own words"


def _entries(st, cfg, now, kind: str) -> list[N.Entry]:
    out = []
    for row in E.pending(st, now):
        if kind_of(row) != kind:
            continue
        item = _item_of(row["subject"])
        is_q = kind == "question"
        verb = row["verb"]
        who = row["requested_by"]
        rid = quote(row["id"])
        what = (
            f"{who} asks (quoted, unchecked): {N.clip(row.get('text', ''), cfg)}"
            if is_q
            else f"{who} asks for `{verb or 'an approval'}`" + (f" on {item}" if item else "")
        )
        why = (
            "an agent asked and no one has answered"
            if is_q
            else f"`{verb or 'this'}` is a person-only act (tier {row['tier'] or '?'}); an agent cannot do it"
        )
        out.append(
            N.make(
                st,
                cfg,
                now,
                kind,
                row["id"],
                what=what,
                why=why,
                since=row["requested_at"],
                default=_question_default(row) if is_q else SAFE_DEFAULT,
                command=(
                    f"ddflow approvals answer {rid} --text '<answer>'"
                    if is_q
                    else HI.terminal_answer(rid, row["min_level"]).strip("`")
                    if row["min_level"] <= SITES.L1
                    else f"ddflow approvals show {rid}"
                ),
                answer=(
                    ""
                    if is_q
                    else f"approve or deny request {rid}"
                    if row["min_level"] <= SITES.L1
                    else HI.terminal_answer(rid, row["min_level"])
                ),
                blocks=[item] if item in st.items else [],
                agents=[who],
                chat_ref="" if is_q else row["id"],
                detail={
                    "ask": row["id"],
                    "verb": verb,
                    **({"question": N.clip(row.get("text", ""), cfg)} if is_q else {}),
                },
            )
        )
    return out


def collect_approval(st, cfg, now, facts):
    return _entries(st, cfg, now, "approval")


def collect_gate_skip(st, cfg, now, facts):
    return _entries(st, cfg, now, "gate_skip")


def collect_gate_partial(st, cfg, now, facts):
    return _entries(st, cfg, now, "gate_partial")


def collect_force_completion(st, cfg, now, facts):
    return _entries(st, cfg, now, "force_completion")


def collect_force_merge(st, cfg, now, facts):
    return _entries(st, cfg, now, "force_merge")


def collect_force_cleanup(st, cfg, now, facts):
    return _entries(st, cfg, now, "force_cleanup")


def collect_phase_complete(st, cfg, now, facts):
    return _entries(st, cfg, now, "phase_complete")


def collect_chore(st, cfg, now, facts):
    return _entries(st, cfg, now, "chore")


def collect_reviewer(st, cfg, now, facts):
    return _entries(st, cfg, now, "reviewer")


def collect_export_ack(st, cfg, now, facts):
    return _entries(st, cfg, now, "export_ack")


def collect_plan(st, cfg, now, facts):
    return _entries(st, cfg, now, "plan")


def collect_question(st, cfg, now, facts):
    return _entries(st, cfg, now, "question")
