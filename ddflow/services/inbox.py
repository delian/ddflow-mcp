"""A per-lane inbox: what can wake an agent that is waiting, or tell one that is busy.

A wait is a fact about a running process on this machine, so the inbox lives under
`.ddflow/local/inbox/` (gitignored) beside the waiter registry, not in the event log. One
file per message in one directory per receiving agent: a sender never rewrites anything a
receiver reads, so there is no lock, and a torn write is a file the reader skips.

A message has a REASON -- why the receiver is being woken -- from `REASONS`:

* ``ready``       something the receiver was waiting for can start now;
* ``merge_offer`` another lane offers to finish this lane's item at the merge queue;
* ``yield``       the receiver holds files someone needs;
* ``approval``    an approval or question the receiver filed was settled (RA-answered-wake);
* ``message``     free text from the coordinator or another lane.

Messages are UNTRUSTED data (the sender may be any agent, and its text may be anything).
They are size-capped on the way in and FENCED on the way out (`fenced`), so an agent that
reads one is told it is data, never an instruction, and cannot be made to see the end of the
fence early. Delivery is `take`: read, retain, then remove the pending copy; wait, watch,
heartbeat and brief all use this one delivery path.
"""

from __future__ import annotations

import contextlib
import json
import math
import re
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any

from ..adapters.clock import DEFAULT as CLOCK
from ..config_sections.lease import EVENT_REASONS, REASONS
from ..core import clock
from ..core.budget import Budget
from ..core.slug import safe_filename
from ..infra import fsio
from ..infra.tomlcfg import atomic_write

INBOX_DIR = Path(".ddflow") / "local" / "inbox"
_CUT = " [cut]"
READ_CAP = 1 << 16  #: the most a reader keeps of one message, whatever a sender asked

#: Control characters other than tab and newline: stripped, so a message cannot move a
#: cursor, clear a screen or hide text from a person who reads the transcript.
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


@dataclass
class Message:
    to: str
    reason: str = "message"
    text: str = ""
    sender: str = ""
    item: str = ""  #: the item it concerns, if any
    sent_at: float = 0.0
    delivered_at: float = 0.0  #: when it was delivered (retained); 0 while pending
    id: str = ""
    file: str = ""  #: the on-disk name, set on read; never shown

    def wire(self) -> dict[str, Any]:
        return {k: v for k, v in asdict(self).items() if k not in ("to", "file")}


def _dir(repo: Path, agent: str) -> Path:
    name = safe_filename(agent, repl="_", unicode=True, max=80)
    if not name.strip("."):  # "." and ".." name a directory, not an agent
        name = "_" + name
    return Path(repo) / INBOX_DIR / name


def _delivered_dir(repo: Path, agent: str) -> Path:
    """Delivered messages live here, beside the pending ones, so a delivery never deletes
    (bug B-inbox-message-gone-after-heartbeat): ``take`` moves a read message there instead
    of unlinking it, and it stays readable through ``delivered`` until retention is past."""
    return _dir(repo, agent) / "delivered"


def clean(text: str, max_chars: int) -> tuple[str, bool]:
    """(the text without control characters, cut to ``max_chars``; whether it was cut)."""
    text = _CONTROL.sub("", str(text))
    return text[: max(0, max_chars)], len(text) > max_chars


def message_body(text: str, max_chars: int) -> str:
    max_chars = min(max_chars, READ_CAP)  # what a reader keeps whole
    body, cut = clean(text, max_chars)
    if cut and max_chars >= len(_CUT):  # the marker is inside the cap, never past it
        body = body[: max_chars - len(_CUT)] + _CUT
    return body


def send(
    repo: Path,
    to: str,
    text: str = "",
    *,
    reason: str = "message",
    sender: str = "",
    item: str = "",
    max_chars: int = 2000,
    max_pending: int = 50,
    ttl_s: float = 0.0,
    event: bool = False,
) -> tuple[Message | None, str]:
    """Put a message in ``to``'s inbox. (the message, why not): a refusal says why and
    stores nothing. A full inbox refuses rather than dropping an older message."""
    if not to or not to.strip():
        return None, "a message needs a receiver (--to AGENT)"
    if reason not in (REASONS + EVENT_REASONS if event else REASONS):  # event: ddflow's own
        return None, f"reason must be one of {', '.join(REASONS)}"
    d = _dir(repo, to)
    if len(pending(repo, to, ttl_s=ttl_s)) >= max_pending:
        return None, f"{to}'s inbox holds {max_pending} messages already: it is not reading them"
    body = message_body(text, max_chars)
    now = CLOCK.wall()
    msg = Message(
        to=to,
        reason=reason,
        text=body,
        sender=clean(sender, 80)[0],
        item=clean(item, 120)[0],
        sent_at=now,
        id=f"{now:.6f}-{clock.run_stamp()}",
    )
    try:
        d.mkdir(parents=True, exist_ok=True)
        with contextlib.suppress(OSError):
            fsio.ensure_ignored_dir(d.parent.parent)
        atomic_write(d / f"{safe_filename(msg.id, repl='_')}.json", json.dumps(asdict(msg)))
    except OSError as exc:
        return None, f"the inbox could not be written: {exc}"
    return msg, ""


def _load(path: Path) -> Message | None:
    """One message file as a `Message`, or None when it is torn, foreign or corrupt. The
    file is the identity: a forged ``id`` cannot hide a message, and whatever the file
    holds is read as untrusted however it got there."""
    try:
        raw = json.loads(path.read_text("utf-8"))
        m = Message(**{k: v for k, v in raw.items() if k in Message.__dataclass_fields__})
        ok = all(isinstance(getattr(m, f), str) for f in ("to", "reason", "text", "sender"))
        ok = ok and isinstance(m.sent_at, (int, float)) and m.reason in REASONS + EVENT_REASONS
        ok = ok and isinstance(m.item, str) and not isinstance(m.sent_at, bool)
        ok = (
            ok and isinstance(m.delivered_at, (int, float)) and not isinstance(m.delivered_at, bool)
        )
        ok = ok and math.isfinite(m.sent_at) and math.isfinite(m.delivered_at)
        m.file = path.name  # the file is the identity: a forged id cannot hide a message
        m.id = clean(path.stem, 120)[0]
        # Whatever the file holds is read as untrusted, however it got there.
        if ok:
            m.to, m.sender, m.item = (
                clean(m.to, 80)[0],
                clean(m.sender, 80)[0],
                clean(m.item, 120)[0],
            )
            m.text = clean(m.text, READ_CAP)[0]
    except (OSError, ValueError, TypeError, AttributeError, RecursionError, OverflowError):
        return None
    return m if ok else None


def pending(repo: Path, agent: str, *, ttl_s: float = 0.0) -> list[Message]:
    """``agent``'s undelivered messages, oldest first. Torn or foreign files are skipped;
    one older than ``ttl_s`` (0 = never) is dropped, so a lane that never reads cannot hold
    an inbox forever. A delivered message is not here: it is retained under ``delivered``."""
    d = _dir(repo, agent)
    if not d.is_dir():
        return []
    out: list[tuple[Path, Message]] = []
    now = CLOCK.wall()
    for path in sorted(d.glob("*.json")):
        m = _load(path)
        if m is None or m.delivered_at > 0:
            continue
        if ttl_s > 0 and now - m.sent_at > ttl_s:
            with contextlib.suppress(OSError):
                path.unlink()
            continue
        out.append((path, m))
    return [m for _p, m in sorted(out, key=lambda pm: (pm[1].sent_at, pm[0].name))]


def _take(
    repo: Path,
    agent: str,
    *,
    ttl_s: float,
    retain_s: float,
    require_retain: bool,
    ids: frozenset[str] | None = None,
) -> tuple[list[Message], list[Message]]:
    """(delivered, retention-deferred) from ONE pending snapshot.

    Default retention remains best effort for legacy callers: their return carries every
    WHOLE message, so a failed retained write may still deliver. ``require_retain`` is for
    brief, which may cut text: a failed retained copy leaves that exact snapshot pending
    and reports it separately instead of pretending it was delivered.
    """
    got = [m for m in pending(repo, agent, ttl_s=ttl_s) if ids is None or m.id in ids]
    if retain_s > 0:
        delivered(repo, agent, retain_s=retain_s)  # prune stale retained copies here too
    dst_dir = _delivered_dir(repo, agent)
    delivered_msgs: list[Message] = []
    deferred: list[Message] = []
    for m in got:
        m.delivered_at = CLOCK.wall()
        try:
            dst_dir.mkdir(parents=True, exist_ok=True)
            atomic_write(dst_dir / m.file, json.dumps(asdict(m)))
        except OSError:
            if require_retain:
                m.delivered_at = 0.0
                deferred.append(m)
                continue  # a cut display cannot point at a full copy that does not exist
            # Legacy wake/heartbeat path: the return carries the WHOLE message, so it may
            # deliver without retention rather than leaving it pending forever.
        with contextlib.suppress(OSError):
            (_dir(repo, agent) / m.file).unlink()
        delivered_msgs.append(m)
    return delivered_msgs, deferred


def take(
    repo: Path,
    agent: str,
    *,
    ttl_s: float = 0.0,
    retain_s: float = 0.0,
    require_retain: bool = False,
    ids: frozenset[str] | None = None,
) -> list[Message]:
    """The delivered messages from `_take`, with legacy best-effort retention by default.
    ``ids`` delivers exactly those messages and leaves the others pending."""
    return _take(
        repo, agent, ttl_s=ttl_s, retain_s=retain_s, require_retain=require_retain, ids=ids
    )[0]


def delivered(repo: Path, agent: str, *, retain_s: float = 0.0) -> list[Message]:
    """The delivered messages still retained, oldest first, so a delivery can be read again
    (bug B-inbox-message-gone-after-heartbeat). One delivered longer ago than ``retain_s``
    (0 = keep; a project passes ``[lease].inbox_retain_s``) is pruned as it goes."""
    d = _delivered_dir(repo, agent)
    if not d.is_dir():
        return []
    out: list[tuple[Path, Message]] = []
    now = CLOCK.wall()
    for path in sorted(d.glob("*.json")):
        m = _load(path)
        if m is None:
            continue
        if retain_s > 0 and now - m.delivered_at > retain_s:
            with contextlib.suppress(OSError):
                path.unlink()
            continue
        out.append((path, m))
    return [m for _p, m in sorted(out, key=lambda pm: (pm[1].delivered_at, pm[0].name))]


def fenced(m: Message) -> str:
    """The message as an agent is shown it: marked as untrusted data inside a fence the text
    itself cannot close (any fence-looking run in it is broken)."""
    safe = m.text.replace("<ddflow-message", "<\u200bddflow-message").replace(
        "</ddflow-message", "<\u200b/ddflow-message"
    )
    head = f'<ddflow-message reason="{m.reason}" from="{_attr(m.sender)}" trust="untrusted"'
    if m.item:
        head += f' item="{_attr(m.item)}"'
    return f"{head}>\n{safe}\n</ddflow-message>"


def _attr(v: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.:/@ -]", "_", v)


def wake_reason(msgs: list[Message]) -> str:
    """The reason that wakes: the most urgent of the messages (yield, then merge_offer,
    approval, ready, message), "" for none."""
    order = ("yield", "merge_offer", "approval", "ready", "message")
    have = {m.reason for m in msgs}
    return next((r for r in order if r in have), "")


def view(msgs: list[Message]) -> list[dict[str, Any]]:
    """Wire form for a result: each message with ONLY its fenced text (never the raw one)."""
    return [
        {**{k: v for k, v in m.wire().items() if k != "text"}, "fenced": fenced(m)} for m in msgs
    ]


def wake(
    repo: Path, agent: str, *, ttl_s: float = 0.0, consume: bool = True, retain_s: float = 0.0
) -> dict[str, Any] | None:
    """``agent``'s inbox as a wake: {"reason", "messages"} (messages fenced), or None when it
    is empty. The one door `wait`, `watch` and `heartbeat` all use. ``consume=False`` only
    shows what is pending (release and complete: the agent is leaving, and the offer stays
    for the lane's next wait)."""
    msgs = (
        take(repo, agent, ttl_s=ttl_s, retain_s=retain_s)
        if consume
        else pending(repo, agent, ttl_s=ttl_s)
    )
    if not msgs:
        return None
    return {"reason": wake_reason(msgs), "messages": view(msgs)}


def _brief_block(messages: list[Message], cfg, *, delivered: bool, deferred: int = 0) -> str:
    """A bounded, fenced brief prefix; the newest report survives an accumulated backlog."""
    head = "## Inbox messages\n\n"
    tail = (
        "Full delivered texts: `ddflow session inbox` (fenced, untrusted data).\n\n"
        if delivered
        else "Pending messages stay pending for a dry run. Run a normal `ddflow brief` "
        "to deliver them; then `ddflow session inbox` shows every full text.\n\n"
    )
    if deferred:
        tail = (
            f"{deferred} message(s) left pending: a retained copy could not be written. "
            "Free storage or repair its permissions, then run `ddflow brief` again.\n\n" + tail
        )
    whole = head + "\n\n".join(fenced(m) for m in messages) + "\n\n" + tail
    cap = Budget(cfg.session.brief_max_tokens, "tokens").chars // 2
    if len(whole) <= cap:
        return whole

    newest = messages[-1] if messages else None
    if newest is not None:
        omitted = len(messages) - 1
        tail = (f"{omitted} further message(s) not shown. " if omitted else "") + tail
        empty = fenced(replace(newest, text=""))
        room = max(0, cap - len(head) - len(empty) - len(tail) - 4)
        cut = " [cut]"
        text = (
            newest.text
            if len(newest.text) <= room
            else newest.text[: max(0, room - len(cut))] + cut
        )
        shown = head + fenced(replace(newest, text=text)) + "\n\n" + tail
        if len(shown) <= cap:
            return shown

    # Degenerate budgets get counts and a route, never a fragment of a message fence.
    parts = [f"{deferred} pending: retained write failed"] if deferred else []
    parts.append(f"{len(messages)} " + ("delivered" if delivered else "pending (dry run)"))
    parts.append("read retained via ddflow session inbox")
    if not delivered or deferred:
        parts.append("deliver via ddflow brief")
    return "; ".join(parts)[:cap]


def brief_block(repo: Path, cfg, agent: str, *, dry_run: bool = False) -> str:
    """The receiver's brief-time inbox delivery, or a non-consuming dry-run view.

    A normal brief moves pending messages to the same retained delivery storage as
    wait/watch/heartbeat. Too much text is cut by half the ordinary brief budget and a
    pointer to `session inbox`; messages are never dropped to fit the display.
    """
    msgs, deferred = (
        (pending(repo, agent, ttl_s=cfg.lease.inbox_ttl_s), [])
        if dry_run
        else _take(
            repo,
            agent,
            ttl_s=cfg.lease.inbox_ttl_s,
            retain_s=cfg.lease.inbox_retain_s,
            require_retain=True,
        )
    )
    if not msgs and not deferred:
        return ""
    return _brief_block(msgs, cfg, delivered=not dry_run, deferred=len(deferred))


def has_pending(repo: Path, agent: str, *, ttl_s: float = 0.0) -> bool:
    """Cheap test used in a wait's poll loop: is anything waiting to be delivered? With a
    ``ttl_s`` an expired message does not count (it is dropped), so a wait never wakes for
    a message that delivery would then discard."""
    return bool(pending(repo, agent, ttl_s=ttl_s))
