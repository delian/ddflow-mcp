"""The `approvals` commands, declared once (RA-cli), and their MCP face (RA-mcp, D-RA-6).

The CLI carries every verb. Over MCP there is NO new tool: four actions of `ddflow_session`
(`ask` files a request and returns its handle at once, `question` does the same for an open
question (HYB-question-relay), `asks` lists the caller's OWN asks,
`withdraw` takes back the caller's own), and the optional `approval` parameter the gated
actions already carry (complete, gate skip, claim, review approve ...). Answering (approve,
deny, revoke, attest) is a person's act and no tool carries it: the answer verbs are not
declared here with a tool, and the API an MCP call reaches has no way to record one."""

from __future__ import annotations

import importlib

from ...core import outcome as O
from ..registry import Command, Param


def _api():
    """`api.approvals` imported when a call is made, so the tool table stays api-free."""
    return importlib.import_module("ddflow.api.approvals")


def _own(repo, agent):
    """The rows of the caller's own asks (never another agent's), with the id they carry."""
    from ...api._base import _load

    log, _cfg, _st = _load(repo, agent)
    out = _api().approvals_list(repo, all_rows=True, agent=agent)
    rows = [r for r in out.data.get("approvals", []) if r["agent"] == log.agent_id]
    return log.agent_id, rows


def _asks(repo, a, agent):
    who, rows = _own(repo, agent)
    if not a.get("all"):
        # a stale answer stays listed: the asker must see that it lapsed (Bfe6f6dca6a)
        rows = [
            r
            for r in rows
            if r["status"].split(",")[0].split(":")[0] in ("pending", "approved", "stale")
            or r["status"] == "answered"
        ]
    text = "\n".join(f"{r['id']}  {r['status']:<14} {r['verb']}" for r in rows) or "no asks"
    return O.ok("approvals.asks", agent=who, asks=rows, text=text)


def _withdraw(repo, a, agent):
    ask_id = a.get("id", "") or ""
    who, rows = _own(repo, agent)
    if ask_id not in {r["id"] for r in rows}:  # asker only, whatever the engine would allow
        return O.refused("approvals.withdraw", f"{ask_id} is not one of {who}'s own asks")
    return _api().approvals_withdraw(repo, ask_id, agent=agent)


def _question(repo, a, agent):
    return importlib.import_module("ddflow.api.approvals_question").approvals_question(
        repo,
        a.get("text", "") or "",
        options=a.get("options") or [],
        item=a.get("item", "") or "",
        key=a.get("key", "") or "",
        agent=agent,
    )


_QUESTION = Command(
    path=("approvals", "question"),
    summary="an agent asks the operator an open question; prints its id at once, and `wait --approval ID` returns the answer",
    tool="ddflow_session_question",
    family="ddflow_session",
    action="question",
    tier="all",
    description="Ask the operator an open question: free text, or one of 2-4 `options`. Returns "
    "its id at once; `ddflow_wait approval=<id>` then hands you the answer, once. A person "
    "answers, never an agent. Asking the same again returns the same id. Not for acts already "
    "authorised in your own worktree (sync, commit, gates, merge, complete).",
    call=_question,
    payload=("id", "new", "item", "next"),
    params=(
        Param(
            "text",
            help="The question, one decision.",
            cli_help="the question: one decision, in plain words",
            required=True,
            positional=True,
        ),
        Param(
            "options",
            repeat=True,
            flag="--option",
            metavar="TEXT",
            help="2-4 choices; omit for a free-text answer.",
            cli_help="one choice (repeat it, 2 to 4 times); none: the person answers in free text",
        ),
        Param(
            "item",
            help="The item it is about (default: the one you hold).",
            cli_help="the item it is about (default: the one item you hold a lease on)",
            default="",
        ),
        Param(
            "key",
            help="Dedupe key: the same key never asks twice.",
            cli_help="dedupe key: a retry with the same key returns the first question, even after its answer was delivered",
            default="",
        ),
    ),
)

_MCP = (
    Command(
        path=(),
        tool="ddflow_session_ask",
        family="ddflow_session",
        action="ask",
        tier="all",
        description="File an approval request for a gated command (complete --force, gate skip, "
        "claim --force ...); returns its id at once and never waits. A person answers out of "
        "band; then pass `approval=<id>` on that exact command. Nothing here can answer.",
        call=lambda repo, a, agent: _api().approvals_request(
            repo,
            a.get("verb", "") or "",
            item=a.get("item", "") or "",
            target=a.get("target", "") or "",
            reason=a.get("reason", "") or "",
            agent=agent,
        ),
        payload=("id", "new", "digest"),
        reason="MCP face of `approvals request`, folded into ddflow_session (D-RA-6)",
        params=(
            Param("verb", help="The gated verb.", required=True),
            Param("item", help="Item it acts on.", default=""),
            Param("target", help="Gate or other target.", default=""),
            Param("reason", help="Why (shown to the person as untrusted).", default=""),
        ),
    ),
    Command(
        path=(),
        tool="ddflow_session_asks",
        family="ddflow_session",
        action="asks",
        own_identity=True,
        tier="all",
        description="Your own approval requests and their state (pending, approved, spent).",
        reason="MCP face of `approvals list`, folded into ddflow_session (D-RA-6)",
        call=_asks,
        payload=("agent", "asks"),
        params=(Param("all", type="boolean", help="Any state.", default=False),),
    ),
    Command(
        path=(),
        tool="ddflow_session_withdraw",
        family="ddflow_session",
        action="withdraw",
        own_identity=True,
        tier="all",
        description="Take back your own approval request while it waits (the asker only).",
        reason="MCP face of `approvals withdraw` / `approvals request` / `approvals list`, folded into ddflow_session (D-RA-6)",
        call=_withdraw,
        payload=("id",),
        params=(Param("id", help="The request id.", required=True),),
    ),
)

_DIGEST = Param(
    "digest",
    default="",
    cli_help="the first characters of the digest `ddflow approvals show` printed (a read-receipt that you looked at this request, not a secret)",
)

COMMANDS: tuple[Command, ...] = (
    *_MCP,
    _QUESTION,
    Command(
        path=("approvals", "list"),
        summary="the approval requests waiting for a person, and the approved ones not yet spent",
        tool="",
        reason="CLI-only with `approvals approve`: the operator's surface",
        params=(Param("all", type="boolean", default=False, cli_help="every request, any state"),),
    ),
    Command(
        path=("approvals", "pending"),
        summary="the requests still waiting for a person, each with its digest and its answer form",
        tool="",
        reason="CLI-only with `approvals approve`: the operator's surface",
        params=(),
    ),
    Command(
        path=("approvals", "log"),
        summary="the audit timeline of approvals (who asked, who answered, which channel and level, what was spent) and what looks wrong",
        tool="",
        reason="CLI-only with the rest of `approvals`: the operator's surface",
        params=(
            Param("verb", default="", cli_help="only this gated verb"),
            Param("agent_filter", default="", cli_help="only this agent's requests"),
            Param("since", default="", cli_help="only requests filed at or after this ISO date"),
            Param(
                "limit",
                type="integer",
                default=None,
                cli_help="newest N approvals plus first N audit findings (default [output].max_rows; 0 lists all when allowed)",
            ),
        ),
    ),
    Command(
        path=("approvals", "show"),
        summary="one request as ddflow rendered it for the person, with its digest and status",
        tool="",
        reason="CLI-only with `approvals approve`: the operator's surface",
        params=(Param("id", required=True, positional=True, cli_help="the request id"),),
    ),
    Command(
        path=("approvals", "why"),
        summary="who or what approved a request (operator, standing window, policy rule, retry rule or none), with the evidence",
        tool="",
        reason="CLI-only with the rest of `approvals`: the operator's surface",
        params=(Param("id", required=True, positional=True, cli_help="the request id"),),
    ),
    Command(
        path=("approvals", "request"),
        summary="an agent files an approval request for a gated command (a refusal does it too)",
        tool="",
        reason="CLI-only: a refusal files the request itself; this is the by-hand form",
        params=(
            Param("verb", required=True, positional=True, cli_help="the gated verb"),
            Param("item", default="", cli_help="the item the command acts on"),
            Param("target", default="", cli_help="the gate or other target"),
            Param("reason", default="", cli_help="why (shown to the person as untrusted text)"),
        ),
    ),
    Command(
        path=("approvals", "ask"),
        summary="the exact AskUserQuestion to put to the person for a request (the harness channel)",
        tool="",
        reason="CLI-only with the rest of `approvals`",
        params=(Param("id", required=True, positional=True, cli_help="the request id"),),
    ),
    Command(
        path=("approvals", "attest"),
        summary="record the person's answer from the harness transcript (never from your word)",
        tool="",
        reason="CLI-only with the rest of `approvals`",
        params=(
            Param("id", positional=True, nargs="?", default="", cli_help="the request id"),
            Param(
                "all",
                type="boolean",
                default=False,
                cli_help="auto-attest every pending request whose canonical question is answered (a chat answer alone approves each)",
            ),
        ),
    ),
    Command(
        path=("approvals", "approve"),
        summary="a PERSON approves one request or every pending one, once (refused under an agent identity)",
        tool="",
        reason="a person's act: refused for every agent identity, so no tool carries it",
        params=(
            Param(
                "ids",
                positional=True,
                nargs="*",
                metavar="ID",
                cli_help="request id(s); `ID:DIGEST` carries the read-receipt prefix inline",
            ),
            Param(
                "all",
                type="boolean",
                default=False,
                cli_help="approve every currently-pending request; each answer still records that request's digest",
            ),
            Param(
                "digest",
                repeat=True,
                cli_help="the read-receipt prefix, one per id in order (repeat, or spell `ID:DIGEST`)",
                metavar="DIGEST",
            ),
        ),
    ),
    Command(
        path=("approvals", "deny"),
        summary="a PERSON denies one request (refused under an agent identity)",
        tool="",
        reason="a person's act: refused for every agent identity, so no tool carries it",
        params=(
            Param("id", required=True, positional=True, cli_help="the request id"),
            _DIGEST,
        ),
    ),
    Command(
        path=("approvals", "answer"),
        summary="a PERSON answers a question ask: free text, or one of its options",
        tool="",
        reason="a person's act: refused for every agent identity, so no tool carries it",
        params=(
            Param("id", required=True, positional=True, cli_help="the question id"),
            Param(
                "text",
                default="",
                cli_help="the answer: one of the question's options, or the free text",
            ),
        ),
    ),
    Command(
        path=("approvals", "revoke"),
        summary="a PERSON takes back an approval that is not spent yet",
        tool="",
        reason="a person's act: refused for every agent identity, so no tool carries it",
        params=(Param("id", required=True, positional=True, cli_help="the request id"),),
    ),
    Command(
        path=("approvals", "withdraw"),
        summary="the asker takes back its own request while it waits",
        tool="",
        reason="CLI-only with the rest of `approvals`",
        params=(Param("id", required=True, positional=True, cli_help="the request id"),),
    ),
)
