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


def _desc(opt: Any) -> str:
    return Q.flat(str(opt.get("description") or "")) if isinstance(opt, dict) else ""


def _listed(opts: list[Any], *, describe: bool) -> str:
    """The options as one line of text: ``label (description)``, or the bare labels."""
    parts = [
        f"{_label(o)} ({_desc(o)})" if describe and _desc(o) else _label(o)
        for o in opts
        if _label(o)
    ]
    return "; ".join(parts)


def _asked(args: Any) -> list[tuple[str, list[Any], bool]]:
    """(text, raw options, multi-select) of each question the call carries."""
    qs = args.get("questions") if isinstance(args, dict) else None
    if not isinstance(qs, list):
        qs = [args]
    found = []
    for q in qs:
        if not isinstance(q, dict):
            continue
        t = Q.flat(str(q.get("question") or q.get("prompt") or q.get("text") or ""))
        if t:
            found.append((t, q.get("options") or [], bool(q.get("multiSelect"))))
    return found


def _labels(opts: list[Any]) -> list[str]:
    return [_label(o) for o in opts if _label(o)]


def _single(found: tuple[str, list[Any], bool]) -> tuple[str, list[str], str]:
    t, opts, _ = found
    described = any(_desc(o) for o in opts)  # bare labels are the choices themselves
    text = t + (f" Options: {_listed(opts, describe=True)}." if described else "")
    options, rec = Q.split_recommended(_labels(opts))
    return text, options, rec


def _as_free_text(found: list[tuple[str, list[Any], bool]]) -> tuple[str, list[str], str]:
    parts = []
    for n, (t, opts, multi) in enumerate(found, 1):
        any_n = " (any number)" if multi else ""
        more = f" Options{any_n}: {_listed(opts, describe=True)}." if opts else ""
        parts.append((f"({n}) " if len(found) > 1 else "") + t + more)
    rec = Q.split_recommended(_labels(found[0][1]))[1] if len(found) == 1 else ""
    return " ".join(parts), [], rec


def extract(args: Any) -> tuple[str, list[str], str] | None:
    """(text, options, recommended) of a question tool's arguments, or None when it asks nothing.
    A single single-choice question keeps its options as the answer choices (their descriptions
    join the text). Several questions, or a multi-select one, become a free-text question whose
    text lists every question and its options: ddflow's choices are exactly one of 2 to 4."""
    found = _asked(args)
    if not found:
        return None
    n = len(_labels(found[0][1]))
    if len(found) == 1 and not found[0][2] and (n == 0 or Q.MIN_OPTIONS <= n <= Q.MAX_OPTIONS):
        return _single(found[0])
    return _as_free_text(found)


def key_of(text: str, options: list[str], item: str = "", rec: str = "") -> str:
    """The retry key: the same call again returns the first question."""
    blob = json.dumps([text, options, item, *([rec] if rec else [])], ensure_ascii=False)
    return "tool-" + digest_of(blob)[:16]


def own_item(st: Any, cfg: Config, agent: str) -> str:
    """The one item ``agent`` holds a live lease on in state ``st``, or "": what a question
    defaults its item to (`approvals question` and the routed tool call share it)."""
    live = st.active_leases(CLOCK.wall(), cfg.lease.grace_s)
    mine = [i for i, lz in live.items() if lz.holder == agent]
    return mine[0] if len(mine) == 1 else ""


def route(repo: Path, agent: str, tool: str, args: Any, cfg: Config) -> str:
    """File the call as a ddflow question and return the refusal text for the model."""
    got = extract(args)
    if got is None:
        return f"ddflow: the {tool} call asked nothing; ask the operator with `ddflow approvals question`."
    text, options, rec = got
    log = EventLog(repo, agent, log_cfg=cfg.log)
    with log_view():
        item = own_item(view_state(log), cfg, agent)
    try:
        filed = Q.file(
            log, cfg, agent=agent, text=text, options=options,
            recommend=rec, item=item, key=key_of(text, options, item, rec), now=CLOCK.wall(),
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
