"""The record-keeping commands, part: the session commands: start, prompt, message, inbox, note, adopt-orphans, end."""

from __future__ import annotations

import argparse

from ....config_sections.lease import REASONS
from ._shared import (
    Command,
    Param,
    _api,
)


def _wake_reason(value: str) -> str:
    if value not in REASONS:
        choices = ", ".join(repr(choice) for choice in REASONS)
        raise argparse.ArgumentTypeError(
            f"invalid choice: {value!r} (choose from {choices}); free text goes in --text"
        ) from None
    return value


_AS_ADDRESS = Param("as_address", help="Verified caller address.", default="")


def _render_inbox(out, _args) -> str:
    parts = [
        (f"Receipt: {m['receipt']['id']}\n" if "receipt" in m else "") + m["fenced"]
        for m in out.data["messages"]
    ]
    if addresses := out.data.get("addresses"):
        parts.append("Your addresses: " + ", ".join(addresses))
    return "\n\n".join(parts) or "no retained inbox messages"


def _render_message(out, _args) -> str:
    if receipt := out.data.get("receipt"):
        notice = f" (live notification {out.data['live']})" if out.data.get("live") else ""
        return f"{receipt['status']} {receipt['id']} for {receipt['recipient']}{notice}"
    return (
        f"queued a {out.data['wake']} message for {out.data['to']} "
        "(pending, not delivered or acknowledged; its next brief can retrieve it)"
    )


def _receipt_command(verb: str, description: str) -> Command:
    return Command(
        path=("session", verb),
        via=("ddflow_session_inbox", "ack" if verb == "ack" else "receipt_id"),
        summary=description,
        description=description,
        call=lambda repo, a, agent: _api().session_inbox(
            repo,
            receipt_id=a["id"],
            as_address=a.get("as_address", "") or "",
            agent=agent,
            ack=verb == "ack",
        ),
        payload=("id", "receipt"),
        render=lambda out, a: f"{a['id']} {out.data['receipt']['status']}",
        params=(Param("id", help="Message receipt ID.", positional=True), _AS_ADDRESS),
    )


def _assign(repo, a, agent):
    return _api().lane_assign(
        repo,
        a.get("lane") or "",
        a.get("text") or "",
        handle=a.get("handle") or "",
        agent=agent,
    )


def _decline(repo, a, agent):
    return _api().session_decline(repo, a.get("session") or "", a.get("text") or "", agent=agent)


def _note(repo, a, agent):
    if a.get("assign"):
        return _assign(repo, a, agent)
    if a.get("decline"):
        return _decline(repo, a, agent)
    return _api().session_note(
        repo,
        a.get("session") or "",
        a.get("text") or "",
        item=a.get("item") or "",
        agent=agent,
    )


_ASSIGN_KEYS = ("lane", "controller", "handle", "chain", "cursor", "next_item")


COMMANDS: tuple[Command, ...] = (
    Command(
        path=("session", "start"),
        tool="ddflow_session_start",
        description="Open a provenance session and optionally register a local inbox.",
        call=lambda repo, a, agent: _api().session_start(
            repo,
            model=a.get("model", "") or "",
            tool=a.get("tool", "") or "",
            mailbox=bool(a.get("mailbox")),
            agent=agent,
        ),
        payload=("session", "address", "mailbox_token"),
        params=(
            Param("model", help="Your model id.", cli_help="", default=""),
            Param("tool", help="Harness name.", cli_help="", default=""),
            Param("mailbox", type="boolean", help="Register a local inbox.", default=False),
        ),
    ),
    Command(
        path=("session", "prompt"),
        tool="ddflow_session_prompt",
        description="Record the operator's prompt once per turn, with secrets redacted before writing.",
        call=lambda repo, a, agent: _api().session_prompt(
            repo,
            a.get("session", "") or "",
            a.get("text", "") or "",
            item=a.get("item", "") or "",
            relayed_by=a.get("relayed_by", "") or "",
            agent=agent,
        ),
        payload=("redactions", "session", "how", "private_spans"),
        params=(
            Param(
                "session",
                help="Session ID (default: latest open).",
                cli_help="the SESSION id (from `session start`), not the text; omitted: the latest open session, else an implicit new one",
                positional=True,
                nargs="?",
                default="",
            ),
            Param(
                "text",
                help="The prompt, verbatim.",
                cli_help="the prompt text; without it, read from piped stdin",
                tool_required=True,
            ),
            Param("item", help="Item it concerns.", cli_help="", default=""),
            Param(
                "relayed_by",
                help="Coordinator who relayed the prompt.",
                cli_help="the coordinator that relayed the words (so the log tells a relay from the operator's own)",
                default="",
            ),
        ),
    ),
    Command(
        path=("session", "message"),
        tool="ddflow_session_message",
        tier="all",
        summary="queue a pending message for another lane (delivery is not acknowledged)",
        description="Queue a fenced notice for a verified session, lane, or legacy agent.",
        call=lambda repo, a, agent: _api().session_message(
            repo,
            a.get("to", "") or "",
            a.get("text", "") or "",
            reason=a.get("reason", "") or "message",
            item=a.get("item", "") or "",
            agent=agent,
            as_address=a.get("as_address", "") or "",
            key=a.get("key", "") or "",
            ttl_s=a.get("ttl_s"),
            decision=a.get("decision", "") or "",
            live=bool(a.get("live")),
            legacy_agent=bool(a.get("legacy_agent")),
        ),
        payload=("to", "sent", "pending", "route", "wake", "id", "receipt", "live", "status"),
        render=_render_message,
        params=(
            Param("to", help="Recipient address or agent ID.", required=True),
            Param(
                "text",
                help="Untrusted notice text.",
                cli_help="the message text",
                tool_required=True,
            ),
            Param(
                "reason",
                help=", ".join(REASONS) + ". Free text in text.",
                cli_help="the wake kind; free text goes in --text",
                cli_type=_wake_reason,
                default="message",
                choices=REASONS,
            ),
            Param("item", help="Related item ID.", default=""),
            Param("decision", help="Decision record ID.", default="", listed_in_family=False),
            Param("key", help="Retry key.", default="", listed_in_family=False),
            Param(
                "ttl_s", type="number", help="Message lifetime in seconds.", listed_in_family=False
            ),
            Param(
                "live",
                type="boolean",
                help="Request live notification.",
                default=False,
                listed_in_family=False,
            ),
            Param(
                "legacy_agent",
                type="boolean",
                help="Use a literal agent ID.",
                default=False,
                listed_in_family=False,
            ),
            _AS_ADDRESS,
        ),
    ),
    Command(
        path=("session", "inbox"),
        tool="ddflow_session_inbox",
        tier="all",
        summary="pick up instance messages or read retained agent messages",
        description="Pick up a local inbox notice, inspect a receipt, or acknowledge pickup.",
        call=lambda repo, a, agent: _api().session_inbox(
            repo,
            agent=agent,
            as_address=a.get("as_address", "") or "",
            receipt_id=a.get("receipt_id", "") or "",
            ack=bool(a.get("ack")),
        ),
        payload=("messages", "count", "addresses", "id", "receipt"),
        wire_shape=(["session", "inbox"], {}),
        render=_render_inbox,
        params=(
            _AS_ADDRESS,
            Param("receipt_id", help="Receipt ID to inspect.", mcp_only=True),
            Param("ack", type="boolean", help="Acknowledge the receipt.", mcp_only=True),
        ),
    ),
    _receipt_command(
        "receipt", "Look up the state of a local message as its sender or verified recipient."
    ),
    _receipt_command(
        "ack", "Acknowledge a local message after pickup as its current verified recipient."
    ),
    Command(
        path=("session", "note"),
        tool="ddflow_session_note",
        description="Record a session note. Assign mode records a lane's ordered work items.",
        call=_note,
        payload=("session", "how", "item", "declined", "private_spans", *_ASSIGN_KEYS),
        flag_exempt={"--items": "session assign passes its ordered item IDs as MCP `text`"},
        params=(
            Param(
                "session",
                help="Session ID (default: latest open).",
                cli_help="the SESSION id (from `session start`), not the text; omitted: the latest open session, else an implicit new one",
                positional=True,
                nargs="?",
                default="",
            ),
            Param(
                "text",
                help="Note or ordered item IDs.",
                cli_help="the note text; without it, read from piped stdin",
                tool_required=True,
            ),
            Param("item", help="Item it concerns.", cli_help="", default=""),
            Param(
                "assign",
                type="boolean",
                help="Assign a lane.",
                mcp_only=True,
                listed_in_family=False,
            ),
            Param(
                "decline",
                type="boolean",
                help="Record a decline: `text` is the reason. The Stop hook then stops offering new work until the operator's next prompt or the agent's next claim.",
                mcp_only=True,
                listed_in_family=False,
            ),
            Param("lane", help="Lane to assign.", mcp_only=True),
            Param("handle", help="Native handle, if known.", mcp_only=True),
        ),
    ),
    Command(
        path=("session", "assign"),
        via=("ddflow_session_note", "assign"),
        summary="record the lane's ordered item chain",
        call=_assign,
        payload=_ASSIGN_KEYS,
        render=lambda out, _args: out.data["text"],
        params=(
            Param("lane", positional=True),
            Param(
                "text", flag="--items", required=True, cli_help="ordered item ids, comma-separated"
            ),
            Param("handle", cli_help="native harness handle, if known"),
        ),
    ),
    Command(
        path=("session", "decline"),
        via=("ddflow_session_note", "decline"),
        summary="decline to continue, with a reason: the Stop hook stops offering new work until the operator speaks or you claim an item",
        call=_decline,
        payload=("session", "how", "declined"),
        render=lambda out, _args: (
            f"declined: {out.data['declined']} (until the operator's next prompt or your next claim)"
        ),
        params=(
            Param(
                "text",
                positional=True,
                required=True,
                cli_help="why you must not continue (e.g. the operator said not to implement)",
            ),
            Param("session", help="Session ID (default: latest open).", default=""),
        ),
    ),
    Command(
        path=("session", "redact"),
        reason="a rare repair of the log that the operator runs or approves; an agent asks for it from its shell with `--approval request`, and the tool list has no room for a verb nobody calls twice",
        summary="blank a leaked text in a recorded event that is not committed yet",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "The event's id: `ddflow --json history --kind session.prompt` (or another kind) lists\n"
            "the newest first. Once the event is committed only a rewrite of git history removes\n"
            "it: rotate the secret. An agent needs the operator's approval (`--approval request`)."
        ),
        call=lambda repo, a, agent: _api().redact_recorded(
            repo,
            a["id"],
            field=a.get("field") or "text",
            reason=a.get("reason", "") or "",
            approval=a.get("approval", "") or "",
            agent=agent,
        ),
        payload=("id", "original_id", "field", "remains"),
        render=lambda out, _args: (
            f"redacted `{out.data['field']}` of {out.data['original_id']}, now {out.data['id']}.\n"
            f"{out.data['remains']}"
        ),
        params=(
            Param("id", cli_help="the event's id", positional=True),
            Param("field", cli_help="the field to blank (default: text)", default="text"),
            Param("reason", cli_help="why, for the note in the log; never the text", default=""),
            Param(
                "approval",
                cli_help="an agent: 'request' files an operator approval; their approval id applies it",
                default="",
            ),
        ),
    ),
    Command(
        path=("session", "adopt-orphans"),
        reason="a one-off backfill an operator runs after ddflow doctor names id-less prompts; agents record with ddflow_session_prompt, which never lacks a session now",
        summary="attach prompts/notes recorded with no session id to a session",
        params=(),
    ),
    Command(
        path=("session", "end"),
        tool="ddflow_session_end",
        description="Close a session with a summary another reader can use to understand its outcome.",
        call=lambda repo, a, agent: _api().session_end(
            repo, a.get("session", "") or "", summary=a.get("summary", "") or "", agent=agent
        ),
        payload=("session",),
        params=(
            Param(
                "session",
                help="Session ID (default: latest open).",
                cli_help="the session id; omitted: your latest open session",
                positional=True,
                nargs="?",
                default="",
            ),
            Param("summary", help="What this session achieved.", cli_help="", default=""),
        ),
    ),
)
