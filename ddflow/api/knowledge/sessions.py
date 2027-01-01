"""Session records: start, the operator's prompts, notes, end, and the history view."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ...adapters import git as GIT
from ...config import csv_list
from ...core import outcome as O
from ...core.redact import strip_private
from ...core.redact_errors import FAILED_MARKER
from ...services import continuation as CS
from ...services import eventcommit as EC
from ...services import handoff_pack as HP
from ...services import inbox as IB
from ...services import session_mail as SM
from ...services import sessions as S
from ...services.logview import log_view
from ...services.wake import sinks as WAKE
from .._base import _load
from ..schedule_tick import lazy as _schedule_tick
from .self_assessment import auto_file


def session_start(
    repo: Path, *, model: str = "", tool: str = "", mailbox: bool = False, agent: str = ""
) -> O.Outcome:
    log, cfg, st = _load(repo, agent)
    data = {"address": "", "mailbox_token": ""}
    if mailbox:
        try:
            binding, token = SM.registration(log, cfg)
        except SM.Refusal as exc:
            return O.refused("session.started", str(exc))
    else:
        binding, token = None, ""
    started = S.start(log, cfg, model=model, agent_tool=tool, mailbox=binding)
    if mailbox:
        data["address"] = SM.Directory(log, cfg, lanes=False).resolve(f"session:{started}").instance
        data["mailbox_token"] = token
    # lazy, never raises
    _schedule_tick(repo, via="session_start", agent=agent, loaded=(log, cfg, st))
    return O.ok("session.started", session=started, **data)


#: Why an empty session record is refused rather than written.
_EMPTY_SESSION_TEXT = (
    "refusing an empty {what}: the text is empty or whitespace-only, and nothing was "
    "recorded. Pass the words with --text (or pipe them on stdin)."
)


@log_view()  # one load: what is appended here and meanwhile is applied to it
def session_prompt(
    repo: Path,
    session: str,
    text: str,
    *,
    item: str = "",
    relayed_by: str = "",
    agent: str = "",
) -> O.Outcome:
    """Record the operator's own words, with credentials redacted before they touch disk.

    Empty or whitespace-only text is refused, recording nothing: an empty prompt in the
    log is a hole `ddflow replay` cannot see as one. A missing session id is not a
    reason to refuse: the latest open session is used, else an implicit one is opened,
    and `how` says which. ``relayed_by`` names the coordinator a relay passed the words
    through (a subagent's answer arrives relayed, not from the operator directly).
    """

    text, spans = strip_private(text or "")
    session = strip_private(session or "")[0]  # an id is a subject: never a span
    if not text.strip():
        return O.failed(
            "session.prompt", _EMPTY_SESSION_TEXT.format(what="prompt"), session=session
        )
    log, cfg, _st = _load(repo, agent)
    if not cfg.session.log_prompts:
        # Nothing is recorded, so no session is opened for it either.
        return O.ok("session.prompt", redactions=0, session=session, how="off")
    sid, how = S.resolve(log, session, opens=False)
    return O.ok(
        "session.prompt",
        redactions=S.prompt(
            log, cfg, sid, text, item=item, relayed_by=relayed_by, opens=how == "harness"
        ),
        session=sid,
        how=how,
        **({"private_spans": spans} if spans else {}),
    )


def session_known(repo: Path, session: str, *, agent: str = "") -> bool:
    """Whether `session` names a session this project has started (open or ended)."""

    log, _cfg, _st = _load(repo, agent)
    return S.is_started(log.read_all(), session)


@log_view()
def session_note(
    repo: Path, session: str, text: str, *, item: str = "", agent: str = ""
) -> O.Outcome:

    text, spans = strip_private(text or "")
    session = strip_private(session or "")[0]  # an id is a subject: never a span
    if not text.strip():
        return O.failed("session.note", _EMPTY_SESSION_TEXT.format(what="note"), session=session)
    log, cfg, _st = _load(repo, agent)
    sid, how = S.resolve(log, session)
    S.note(log, cfg, sid, text, item=item)
    return O.ok(
        "session.note",
        session=sid,
        how=how,
        item=item or "",
        **({"private_spans": spans} if spans else {}),
    )


@log_view()
def session_decline(repo: Path, session: str, reason: str, *, agent: str = "") -> O.Outcome:
    """Record that this agent declines to continue, with its reason: ddflow's Stop-hook offers of
    new work then stop until the operator's next prompt or until the agent takes an item
    (Bbaff62ba06). A reason is required; nothing here lifts or extends a limit of the hook."""
    reason, spans = strip_private(reason or "")
    if not reason.strip():
        return O.failed(
            "session.decline", _EMPTY_SESSION_TEXT.format(what="decline reason"), session=session
        )
    log, cfg, _st = _load(repo, agent)
    session = strip_private(session or "")[0]
    sid, how = S.resolve(log, session)
    S.note(log, cfg, sid, CS.decline_text(reason), source=CS.DECLINE_SOURCE)
    return O.ok(
        "session.decline",
        session=sid,
        how=how,
        declined=reason.strip(),
        **({"private_spans": spans} if spans else {}),
    )


def _notify_message(log, cfg, repo: Path, receipt: dict, fresh: bool) -> str:
    if not fresh:
        return "replayed"
    if cfg.wake.sink != "command":
        return "unsupported"
    # The configured notifier sees only the verified route and receipt ID. The mailbox
    # committed already. A notifier failure cannot roll back that acceptance.
    try:
        result = WAKE.wake(log, cfg, repo, receipt["recipient"], "message", receipt["id"])
    except (OSError, ValueError):
        return "failed"
    return "accepted" if result.ok else "failed"


def session_message(  # noqa: PLR0913 -- shared CLI/MCP message fields
    repo: Path,
    to: str,
    text: str,
    *,
    reason: str = "message",
    item: str = "",
    agent: str = "",
    as_address: str = "",
    key: str = "",
    ttl_s: float | None = None,
    decision: str = "",
    live: bool = False,
    legacy_agent: bool = False,
) -> O.Outcome:
    """Queue a local instance or legacy agent message. Queue acceptance leaves it pending."""
    log, cfg, _st = _load(repo, agent)
    if not legacy_agent and to.startswith(("session:", "lane:")):
        try:
            receipt, fresh = SM.queue(
                log,
                cfg,
                to,
                text,
                actor=as_address,
                reason=reason or "message",
                item=item,
                decision=decision,
                key=key,
                ttl_s=ttl_s,
            )
        except SM.Refusal as exc:
            return O.refused("session.message", str(exc), to=to, status="refused")
        if receipt["status"] == "refused":
            return O.refused("session.message", receipt["reason"], to=to, receipt=receipt)
        notice = _notify_message(log, cfg, repo, receipt, fresh) if live else ""
        return O.ok(
            "session.message",
            to=to,
            sent=False,
            pending=receipt["status"] == "queued",
            route="session_inbox",
            wake=reason or "message",
            id=receipt["id"],
            receipt=receipt,
            live=notice,
        )
    if as_address or key or ttl_s is not None or decision or live:
        return O.refused(
            "session.message",
            "instance messaging options require a session: or lane: address",
            to=to,
        )
    msg, why = IB.send(
        repo,
        to,
        text,
        reason=reason or "message",
        sender=cfg.agent.id or log.agent_id,
        item=item,
        max_chars=cfg.lease.inbox_max_chars,
        max_pending=cfg.lease.inbox_max_pending,
        ttl_s=cfg.lease.inbox_ttl_s,
    )
    if msg is None:
        if "inbox holds" in why:
            why += (
                "; this message was NOT stored or sent. Retry after the receiver runs "
                "`ddflow brief` to drain it, or return its text as the task result to the "
                "control session that launched you: ddflow has no generic controller wake "
                "port here and cannot prove a harness acknowledged it"
            )
        return O.failed("session.message", why, to=to, sent=False, pending=False, route="")
    pending = {"sent": False, "pending": True, "route": "next_brief"}
    if cfg.handoff_pack.record_directives:
        # The inbox is local files a restart may lose; the log keeps what the lead told whom.
        try:
            sid, _how = S.resolve(log, "")
            HP.record_directive(log, cfg, sid, to, text, item=item)
        except OSError:  # already queued: a failed log copy must not look like a failed queue
            return O.ok(
                "session.message",
                to=to,
                wake=msg.reason,
                id=msg.id,
                recorded=False,
                **pending,
            )
    return O.ok("session.message", to=to, wake=msg.reason, id=msg.id, **pending)


def session_inbox(
    repo: Path,
    *,
    agent: str = "",
    as_address: str = "",
    receipt_id: str = "",
    ack: bool = False,
) -> O.Outcome:
    """Pick up local mail, or address a receipt without picking up other messages."""
    if receipt_id or ack:
        if not receipt_id:
            return O.refused("session.inbox", "acknowledgement requires a receipt ID")
        out = _receipt_outcome(repo, receipt_id, agent=agent, as_address=as_address, ack=ack)
        out.data.update(messages=[], count=0, addresses=[])
        return out
    log, cfg, _st = _load(repo, agent)
    try:
        addressed, addresses = SM.inbox(log, cfg, actor=as_address)
    except SM.Refusal as exc:
        return O.refused("session.inbox", str(exc))
    legacy = (
        []
        if as_address
        else IB.view(IB.delivered(repo, log.agent_id, retain_s=cfg.lease.inbox_retain_s))
    )
    messages = [*legacy, *addressed]
    return O.ok(
        "session.inbox",
        messages=messages,
        count=len(messages),
        addresses=addresses,
        id="",
        receipt=None,
    )


def _receipt_outcome(
    repo: Path, id: str, *, as_address: str = "", agent: str = "", ack: bool = False
) -> O.Outcome:
    """Look up a receipt, or acknowledge it as the exact current recipient."""
    log, cfg, _st = _load(repo, agent)
    key = "session.ack" if ack else "session.receipt"
    try:
        receipt = SM.receipt(log, cfg, id, actor=as_address, ack=ack)
    except SM.Refusal as exc:
        return O.refused(key, str(exc), id=id, receipt=None)
    return O.ok(key, id=id, receipt=receipt)


def session_adopt_orphans(repo: Path, *, agent: str = "") -> O.Outcome:
    """Attach prompts and notes recorded with no session id to the nearest session."""

    log, _cfg, _st = _load(repo, agent)
    return O.ok("session.adopted", adopted=S.adopt_orphans(log))


def _event_shards(log, event_id: str) -> list[Path]:
    found: list[Path] = []
    for shard in log.shards():
        lines = shard.read_text(encoding="utf-8").splitlines()
        for raw in lines:
            try:
                if json.loads(raw).get("id") == event_id:
                    found.append(shard)
                    break
            except (ValueError, TypeError, AttributeError):
                continue
    return found


def _has_event_id(text: str, event_id: str) -> bool:
    for raw in text.splitlines():
        try:
            if json.loads(raw).get("id") == event_id:
                return True
        except (ValueError, TypeError, AttributeError):
            continue
    return False


def _head_commit_state(toplevel: Path, rel: str, event_id: str) -> str:
    head = GIT.run(toplevel, "rev-parse", "--verify", "HEAD")
    if not head.ok:
        err = (head.err or "").lower()
        return (
            "uncommitted"
            if ("needed a single revision" in err or "unknown revision" in err)
            else "unknown"
        )
    res = GIT.run(toplevel, "show", f"HEAD:{rel}")
    if res.ok:
        return "committed" if _has_event_id(res.text(), event_id) else "uncommitted"
    err = (res.err or "").lower()
    return "uncommitted" if ("does not exist" in err or "not in 'head'" in err) else "unknown"


def _index_commit_state(toplevel: Path, rel: str, event_id: str) -> str:
    ls = GIT.run(toplevel, "ls-files", "--error-unmatch", rel)
    if not ls.ok:
        err = (ls.err or "").lower()
        return "uncommitted" if "did not match any file" in err else "unknown"
    idx = GIT.run(toplevel, "show", f":{rel}")
    if not idx.ok:
        return "unknown"
    return "staged" if _has_event_id(idx.text(), event_id) else "uncommitted"


def _history_commit_state(toplevel: Path, rel: str, event_id: str) -> str:
    hist = GIT.run(toplevel, "log", "-n", "1", "--all", "-S", event_id, "--format=%H", "--", rel)
    if hist.ok:
        return "committed" if hist.text().strip() else "uncommitted"
    err = (hist.err or "").lower()
    if "does not have any commits yet" in err or "bad default revision" in err:
        return "uncommitted"
    return "unknown"


def _commit_state(root: Path, shard: Path, event_id: str, *, with_history: bool = True) -> str:
    """Return 'committed', 'staged', 'uncommitted', or 'unknown' (fail-closed)."""
    top = GIT.run(root, "rev-parse", "--show-toplevel")
    if not top.ok:
        err = (top.err or "").lower()
        return "uncommitted" if "not a git repository" in err else "unknown"
    toplevel = Path(top.text().strip())
    try:
        rel = shard.resolve().relative_to(toplevel.resolve()).as_posix()
    except ValueError:
        return "unknown"
    if with_history:
        hist_state = _history_commit_state(toplevel, rel, event_id)
        if hist_state != "uncommitted":
            return hist_state
    head_state = _head_commit_state(toplevel, rel, event_id)
    if head_state != "uncommitted":
        return head_state
    return _index_commit_state(toplevel, rel, event_id)


def _check_uncommitted_shards(
    root: Path, shards: list[Path], event_id: str, *, with_history: bool
) -> O.Outcome | None:
    for shard in shards:
        state = _commit_state(root, shard, event_id, with_history=with_history)
        if state == "committed":
            return O.refused(
                "session.redacted",
                f"event {event_id!r} is already committed to git history; redacting the "
                "working copy will not remove it from git history (a person must scrub "
                "history and rotate any secret)",
                id=event_id,
            )
        if state == "staged":
            return O.refused(
                "session.redacted",
                f"event {event_id!r} is staged in the git index; unstage the shard before "
                "redacting so git commit cannot record the unredacted copy",
                id=event_id,
            )
        if state != "uncommitted":
            return O.failed(
                "session.redacted",
                f"cannot determine whether event {event_id!r} is committed to git history",
                id=event_id,
            )
    return None


def session_redact(
    repo: Path,
    event_id: str,
    *,
    field: str = "text",
    reason: str = "",
    agent: str = "",
    spend: Callable[[Any], O.Outcome | None] | None = None,
) -> O.Outcome:
    """Redact one free-text field of an uncommitted event in place, keeping log validity.
    ``spend`` is asked under the log's lock when nothing else stands in the way of the rewrite:
    its refusal is the answer, and an approval is spent only on a rewrite that follows."""

    log, _cfg, _st = _load(repo, agent)
    # Run the expensive git history probe outside the append lock, then re-verify index/HEAD under it.
    try:
        pre_shards = _event_shards(log, event_id)
    except OSError as exc:
        return O.failed(
            "session.redacted", f"cannot verify shard history for {event_id!r}: {exc}", id=event_id
        )
    if pre_shards:
        refusal = _check_uncommitted_shards(log.root, pre_shards, event_id, with_history=True)
        if refusal is not None:
            return refusal
    with log.transaction():
        ev = log._find_event(event_id)
        if ev is None:
            return O.failed("session.redacted", f"no event {event_id!r}", id=event_id)
        if field not in ev.data:
            return O.failed(
                "session.redacted", f"no field {field!r} in event {event_id!r}", id=event_id
            )
        try:
            shards = _event_shards(log, event_id)
        except OSError as exc:
            return O.failed(
                "session.redacted",
                f"cannot verify shard history for {event_id!r}: {exc}",
                id=event_id,
            )
        if not shards:
            return O.failed(
                "session.redacted", f"no shard found for event {event_id!r}", id=event_id
            )
        refusal = _check_uncommitted_shards(log.root, shards, event_id, with_history=False)
        if refusal is not None:
            return refusal
        if spend is not None and (refused := spend(log)) is not None:
            return refused
        redacted = None
        for _ in range(len(shards)):
            if log._find_event(event_id) is None:
                break
            _original, redacted = log.redact_event_text(event_id, field, FAILED_MARKER)
        assert redacted is not None
        refusal = _check_uncommitted_shards(log.root, shards, event_id, with_history=False)
        if refusal is not None:
            note_subject = ev.subject if ev.kind.startswith("session.") else ""
            why = reason.strip() or "manual redaction"
            log.append(
                "session.note",
                note_subject,
                {"text": f"redacted event {redacted.id} ({field}): {why}", "item": ""},
            )
            return O.Outcome(
                refusal.kind,
                {**refusal.data, "redacted_id": redacted.id},
                exit=refusal.exit,
                reason=f"{refusal.reason} (working copy updated to {redacted.id})",
            )
        note_subject = ev.subject if ev.kind.startswith("session.") else ""
        why = reason.strip() or "manual redaction"
        log.append(
            "session.note",
            note_subject,
            {"text": f"redacted event {redacted.id} ({field}): {why}", "item": ""},
        )
    return O.ok("session.redacted", id=redacted.id, original_id=event_id, field=field)


def _own_globs(log: Any, st: Any) -> list[str]:
    """The globs of the items the caller claimed since its last session started, or of its last
    item when it opened none: the files that can be its own."""
    mine = [e for e in log.read_all() if e.agent == log.agent_id]
    since = max((e.ts for e in mine if e.kind == "session.started"), default="")
    claims = [e for e in mine if e.kind == "lease.acquired"]
    claims = [e for e in claims if e.ts >= since] if since else claims[-1:]
    items = (st.items.get(rid) for rid in dict.fromkeys(e.subject for e in claims))
    return [glob for it in items if it is not None for glob in it.globs]


def session_end(repo: Path, session: str = "", *, summary: str = "", agent: str = "") -> O.Outcome:
    """End ``session``, or without an id the caller's open one, then commit the event log and name
    any dirty file of its own items. A caller with no open session still gets the rest (``session`` is "")."""
    log, cfg, st = _load(repo, agent)
    try:
        with (
            log_view(),
            log.decide_then_append(lambda: SM.Directory(log, cfg, lanes=False)) as directory,
        ):
            session = S.to_end(log, session)
            if session:
                directory.check_close(session)
                S.end(log, session, summary=summary)
    except SM.Refusal as exc:
        return O.refused("session.ended", str(exc), session=session)
    assessed = auto_file(repo, text=summary, trigger="session_end", agent=agent)
    return O.ok(
        "session.ended",
        session=session,
        self_assessment=assessed.data,
        **EC.end_of_run(log, cfg, "stop", "stop", own=_own_globs(log, st)),
    )


def history(
    repo: Path,
    *,
    item: str = "",
    kind: str = "",
    since: str = "",
    limit: int = 40,
    agent: str = "",
    by_agent: str = "",
    tail: int = 0,
) -> O.Outcome:
    """One reverse-chronological timeline of everything that happened.

    `by_agent` keeps one agent's shard only (`agent` is the CALLER's identity, not a
    filter). `tail=N` is the last N events oldest-first, like `tail`, and overrides `limit`.

    Ordered by `(lamport, agent, id)` like everything else — NOT by wall-clock timestamp.
    Two agents on two machines have two clocks, and sorting a merged history by `ts` would
    interleave them wrongly while looking perfectly plausible.
    """
    log, _cfg, _st = _load(repo, agent)
    events = log.read_all()
    if item:
        events = [e for e in events if e.subject == item]
    if kind:
        wanted = set(csv_list(kind))
        events = [e for e in events if e.kind in wanted or e.kind.split(".")[0] in wanted]
    if since:
        events = [e for e in events if e.ts >= since]
    if by_agent:
        events = [e for e in events if e.agent == by_agent]
    events = sorted(events, key=lambda e: (e.lamport, e.agent, e.id), reverse=True)
    shown = events[:tail][::-1] if tail and tail > 0 else events[:limit]
    data: dict[str, Any] = {
        "total": len(events),
        "shown": len(shown),
        "events": [
            {
                "id": e.id,
                "at": e.ts,
                "lamport": e.lamport,
                "agent": e.agent,
                "kind": e.kind,
                "subject": e.subject,
                "data": e.data,
            }
            for e in shown
        ],
        "_render": {"events": shown, "total": len(events)},
    }
    if not shown:
        return O.nothing("history", "Nothing in the history matches.", **data)
    return O.ok("history", **data)
