"""`brief --for-agent`: the standard launch brief of a subagent working one item.

Part of the `brief` command; the text is `services.agent_brief`'s and the template's, this
gathers what the item adds to it (decisions, lessons) from the log."""

from __future__ import annotations

import os
from pathlib import Path

from ..core import outcome as O
from ..core import provenance as PV
from ..core.budget import approx_tokens
from ..infra import worktree as W
from ..infra.store import Store
from ..services import agent_brief as AB
from ..services import brief_roles as BR
from ..services import harnessreg as HR
from ..services import launchbrief as LBS
from ..services import lesson_snippet as LS
from ..services import prompts as P
from ..services import searchcore as SC
from ..services import testrun as TR
from ..services.guidance import charter as CH
from ..services.guidance import inject as GI
from ..views.markdown import BRIEF_DECISION_CHARS
from ._base import _load


def _decision_lines(cfg, st, item: str) -> tuple[list[str], int]:
    """The decisions that govern the item, one fenced line each (cut as `brief` cuts them),
    ranked by `agent_brief.decision_order`, and how many there are."""
    applied = GI.for_item(cfg, st, item).applied
    operator = {d.id for d in st.decisions.values() if PV.decision_origin(d).trust == PV.OPERATOR}
    pins = [i for i in cfg.session.agent_brief_pin_decisions if i in st.decisions]
    lines = []
    for did in AB.decision_order(applied, pins, operator):
        if did not in st.decisions:
            continue
        d = st.decisions[did]
        text = d.decision
        if len(text) > BRIEF_DECISION_CHARS:
            text = text[:BRIEF_DECISION_CHARS].rsplit(" ", 1)[0] + " …"
        line = "- " + PV.fence("decision", d.id, f"**{d.title}** — {text}", PV.decision_origin(d))
        lines.append(line + (f"  (SUPERSEDED by {d.superseded_by})" if d.superseded_by else ""))
    return lines, len(lines)


def _lessons(cfg, store, st, query: str, count: int) -> list[AB.Lesson]:
    hits = SC.search_table(store, "lessons", query, count) if query and count > 0 else []
    lessons = []
    for ls in hits:
        lesson_id = ls.get("id", "")
        rule = LS.snippet(ls, cfg.lessons.snippet_chars)
        rec = st.lessons.get(lesson_id)
        origin = PV.lesson_origin(rec) if rec else PV.Origin(PV.UNKNOWN)
        text = f"**{PV.lesson_title(ls)}** — {rule}"
        lessons.append(AB.Lesson(lesson_id, "- " + PV.fence("lesson", lesson_id, text, origin)))
    return lessons


def brief_role(
    repo: Path, *, role: str, item: str = "", phase: str = "", agent: str = ""
) -> O.Outcome:
    """`brief --role R`: the project's rules for a role (`services.brief_roles`), exit 1 for an
    unknown role."""
    if role not in BR.ROLES:
        return O.failed("brief", BR.unknown_role(role), text="")
    _log, cfg, _loaded = _load(repo, agent)
    st = Store(repo, cfg).ensure(_log)
    text = BR.render(cfg, st, role, item=item, phase=phase)
    return O.ok("brief", text=text, role=role, approx_tokens=approx_tokens(text))


def agent_brief(
    repo: Path, *, item: str, for_agent: str, note: str = "", role: str = "", agent: str = ""
) -> O.Outcome:
    """The launch brief of subagent ``for_agent`` for ``item``: the standard text, then the
    item's own part. Exit 1 for an unknown item or an unusable agent name."""
    log, cfg, _loaded = _load(repo, agent)
    store = Store(repo, cfg)
    st = store.ensure(log)
    if role and role not in BR.ROLES:
        return O.failed("brief", BR.unknown_role(role), text="")
    if not AB.AGENT_NAME.fullmatch(for_agent or ""):
        return O.failed(
            "brief", f"{for_agent!r} is not a usable agent name (letters, digits, . _ -)", text=""
        )
    it = st.items.get(item)
    if it is None or it.removed:
        return O.failed("brief", f"no item {item!r}: `ddflow list` shows the ids", text="")
    try:
        tmpl = P.resolve("agent_brief", repo, P.overrides_from(cfg))
        decisions, total = _decision_lines(cfg, st, item)
        charter = CH.block(st, cfg, item=item)
        facts = AB.Facts(
            agent=for_agent,
            item=item,
            title=it.title,
            body=it.body.strip(),
            globs=list(it.globs),
            needs=list(it.needs),
            base=cfg.worktree.base_ref or W.default_branch(W.repo_root(repo)),
            lease_s=cfg.lease.ttl_s,
            heartbeat_s=cfg.lease.heartbeat_s,
            ask_wait_s=cfg.agent.ask_wait_s,
            test_advise=cfg.test.advise,
            one_test=TR.one_test(repo, cfg, repo),
            note=note.strip(),
            extra="\n\n".join(
                x
                for x in (
                    cfg.session.agent_brief_extra.strip(),
                    BR.render(cfg, st, role, item=item) if role else "",
                )
                if x
            ),
            rules=[charter] if charter else [],
            decisions=decisions,
            decisions_all=total,
            lessons=_lessons(
                cfg,
                store,
                st,
                f"{it.title} {it.body} {' '.join(it.tags)}",
                cfg.session.agent_brief_lessons,
            ),
        )
        pinned = len({i for i in cfg.session.agent_brief_pin_decisions if i in st.decisions})
        shown = max(cfg.session.agent_brief_decisions, pinned)
        facts.decisions = decisions[: max(0, shown)]
        size = LBS.sizing(cfg.session, HR.detect(os.environ))
        off = [*cfg.session.agent_brief_off, *(LBS.LEAN_OFF if size.lean else ())]
        facts.lean_note = LBS.LEAN_NOTE if size.lean else ""
        got = AB.render(tmpl, facts, off=off, max_chars=size.cap)
    except P.TemplateError as exc:
        return O.failed("brief", str(exc), text="")
    return O.ok(
        "brief",
        brief=got["text"],
        text=got["text"],
        item=item,
        for_agent=for_agent,
        sections=got["sections"],
        lessons_shown=got["lessons_shown"],
        over=got["over"],
        approx_tokens=approx_tokens(got["text"]),
    )
