"""An agent's own question tool, turned into a ddflow question (HYB-route-agent-questions).

A lane's harness has a question tool (Claude's AskUserQuestion, Kilo's and opencode's `question`,
Codex's `request_user_input`) that a headless run cannot answer. The lane's pre-tool check calls
`route` with the tool call: the question is filed as an ordinary ddflow question (same id, same
wake, same answer path as `ddflow approvals question`) and the call is refused with the id and the
command that returns the answer. Which tools count is descriptor data (`[hooks] question_tools`);
the call's shape is the common one (`questions: [{question, options: [{label}]}]`, or a bare
`question`/`options`). Nothing here answers: a person does."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from ..adapters.clock import DEFAULT as CLOCK
from ..config import Config
from ..infra.log import EventLog
from . import attention_asks as AT
from . import harnessreg
from .approvals import question as Q
from .ask.engine import digest_of
from .logview import log_view, view_state


def question_tools(harness: str) -> frozenset[str]:
    """The lower-cased names of ``harness``'s own question tools (descriptor data)."""
    d = harnessreg.get(harness) if harness else None
    return frozenset(t.lower() for t in d.hooks.question_tools) if d and d.hooks else frozenset()


def _label(opt: Any) -> str:
    if isinstance(opt, dict):
        opt = opt.get("label") or opt.get("value") or opt.get("text") or ""
    return Q.flat(str(opt))


def extract(args: Any) -> tuple[str, list[str], str] | None:
    """(text, options, recommended) of a question tool's arguments, or None when it asks nothing.
    Several questions become one text; options are kept only for a single question."""
    if not isinstance(args, dict):
        return None
    qs = args.get("questions")
    if not isinstance(qs, list):
        qs = [args]
    texts, options = [], []
    for q in qs:
        if not isinstance(q, dict):
            continue
        t = Q.flat(str(q.get("question") or q.get("prompt") or q.get("text") or ""))
        if t:
            texts.append(t)
            options = [_label(o) for o in q.get("options") or [] if _label(o)]
    if not texts:
        return None
    if len(texts) > 1:
        options = []
        text = " ".join(f"({i}) {t}" for i, t in enumerate(texts, 1))
    else:
        text = texts[0]
    options, rec = Q.split_recommended(options)
    return text, options, rec


def key_of(text: str, options: list[str], item: str = "") -> str:
    """The retry key: the same call again returns the first question."""
    blob = json.dumps([text, options, item], ensure_ascii=False)
    return "tool-" + digest_of(blob)[:16]


def own_item(log: EventLog, cfg: Config, agent: str) -> str:
    """The one item ``agent`` holds a live lease on, or "" (what `approvals question` defaults to)."""
    with log_view():
        live = view_state(log).active_leases(CLOCK.wall(), cfg.lease.grace_s)
    mine = [i for i, lz in live.items() if lz.holder == agent]
    return mine[0] if len(mine) == 1 else ""


def route(repo: Path, agent: str, tool: str, args: Any, cfg: Config) -> str:
    """File the call as a ddflow question and return the refusal text for the model."""
    got = extract(args)
    if got is None:
        return f"ddflow: the {tool} call asked nothing; ask the operator with `ddflow approvals question`."
    text, options, rec = got
    log = EventLog(repo, agent, log_cfg=cfg.log)
    item = own_item(log, cfg, agent)
    try:
        filed = Q.file(
            log, cfg, agent=agent, text=text, options=options if len(options) >= Q.MIN_OPTIONS else [],
            recommend=rec, item=item, key=key_of(text, options, item), now=CLOCK.wall(),
        )  # fmt: skip
    except Q.AskRefused as exc:
        return f"ddflow: your {tool} question was not filed: {exc}"
    if filed.new:
        AT.announce(log, cfg, filed.id)
    if filed.delivered:  # used once already: it is read, not waited for
        return (
            f"ddflow: your {tool} question {filed.id} was already answered and the answer handed "
            f"over: `ddflow approvals show {filed.id}` shows it. Do not call {tool} again."
        )
    wait = f"ddflow wait --approval {filed.id} --timeout {cfg.agent.ask_wait_s}"
    state = "filed" if filed.new else "already asked"
    return (
        f"ddflow: a lane's {tool} tool reaches no person, so your question is now ddflow "
        f"question {filed.id} ({state}). Do not call {tool} again. A person answers it: run "
        f"`{wait}` for the answer (repeat while it times out). If nobody answers, park the item "
        f"with a note naming {filed.id} and end; never guess."
    )
