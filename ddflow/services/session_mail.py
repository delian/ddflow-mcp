"""Same-clone session and lane instance addresses for the local inbox."""

from __future__ import annotations

import math
import secrets
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path

from ..adapters.clock import DEFAULT as CLOCK
from ..adapters.digest import content_digest, of_obj
from ..adapters.env import DEFAULT as ENV
from ..config_sections.lease import REASONS
from ..core.model import fold
from ..infra import procowner as PO
from ..infra.localstore import LocalStore
from ..infra.worktree import load_path
from . import inbox as IB
from .lanes import owner as OW
from .logview import in_log_view, log_view, view_events, view_state
from .sessions import harness_session_id

_BOOK = "instances.json"
_ACTIVE = {"queued", "available"}


class Refusal(ValueError):
    """A caller, address or request could not be verified."""


@dataclass(frozen=True)
class Address:
    kind: str
    name: str
    epoch: str
    agent: str
    verifier: str = ""
    process: str = ""
    worktree: str = ""
    owner_session: str = ""

    @property
    def target(self) -> str:
        return f"{self.kind}:{self.name}"

    @property
    def instance(self) -> str:
        return f"{self.target}@{self.epoch}"


def registration(log, cfg) -> tuple[dict, str]:
    """A session is bound to its local harness process or a private caller capability."""
    clone = log.clone_id()
    if not clone:
        raise Refusal("instance messaging requires a ddflow-managed local checkout")
    here = OW.current_instance(cfg)
    token = "" if here else secrets.token_urlsafe()
    return {
        "clone": clone,
        "boot_id": PO.boot_id(),
        "process": content_digest(here.key) if here else "",
        "verifier": content_digest(token) if token else "",
        "instance": asdict(here) if here else None,
    }, token


class Directory:
    """Addresses resolved from one ledger snapshot, valid until the log changes."""

    def __init__(self, log, cfg, *, lanes: bool = True) -> None:
        self.log = log
        self.now = CLOCK.wall()
        self.here = OW.current_instance(cfg)
        self.process = content_digest(self.here.key) if self.here else ""
        self.local_process = PO.Instance("", PO.boot_id(), PO.pid_namespace(), PO.hostname(), 0, "")
        self.clone = log.clone_id(create=False)
        events = view_events(log)
        self.sessions: dict[str, Address] = {}
        self.lanes: dict[str, Address] = {}
        self.ambiguous: set[str] = set()
        self.reused: set[str] = set()
        self._read_sessions(events)
        self.state = None
        if lanes:
            self.state = view_state(log) if in_log_view() else fold(events, strict=False)
        if self.state is not None and self.clone:
            self._read_lanes(events, cfg.lease.grace_s)

    def _registered_session(self, event) -> Address | None:
        mailbox = event.data.get("mailbox")
        if not isinstance(mailbox, dict) or not self.clone or mailbox.get("clone") != self.clone:
            return None
        boot = mailbox.get("boot_id")
        if boot and boot != self.local_process.boot_id:
            return None
        process, verifier = mailbox.get("process"), mailbox.get("verifier")
        if (
            not isinstance(process, str)
            or not isinstance(verifier, str)
            or not (process or verifier)
        ):
            return None
        if process:
            try:
                registered = PO.Instance(**mailbox["instance"])
            except (KeyError, TypeError):
                return None
            if (
                content_digest(registered.key) != process
                or PO.verdict(registered, self.local_process)[0] != "alive"
            ):
                return None
        return Address("session", event.subject, event.id, event.agent, verifier, process)

    def _read_sessions(self, events) -> None:
        owners: dict[str, set[str]] = {}
        for event in events:
            if event.kind == "session.ended":
                self.sessions.pop(event.subject, None)
            elif event.kind == "session.started":
                sid = event.subject
                seen = owners.setdefault(sid, set())
                if seen:
                    self.reused.add(f"session:{sid}")
                seen.add(event.agent)
                if len(seen) > 1:
                    self.ambiguous.add(f"session:{sid}")
                self.sessions.pop(sid, None)
                if address := self._registered_session(event):
                    self.sessions[sid] = address

    def _read_lanes(self, events, grace_s: int) -> None:
        current = OW.latest(events)
        for item, lease in self.state.active_leases(self.now, grace_s).items():
            record = self.state.items[item]
            if lease.clone != self.clone or not lease.event or not lease.started:
                continue
            if record.terminal or record.removed:
                continue
            owner = current.get(lease.holder)
            if not lease.worktree and not owner:
                continue
            if owner and PO.verdict(owner.instance, self.local_process)[0] != "alive":
                continue
            process = content_digest(owner.instance.key) if owner else ""
            epoch = of_obj([lease.event, owner.epoch, process]) if owner else lease.event
            self.lanes[lease.event] = Address(
                "lane",
                lease.event,
                epoch,
                lease.holder,
                process=process,
                worktree=lease.worktree,
                owner_session=lease.session or "",
            )
            # An unversioned lease ID cannot resolve to a replacement owner.
            if owner:
                self.reused.add(f"lane:{lease.event}")

    def resolve(self, target: str) -> Address:
        base, sep, epoch = target.rpartition("@")
        base = base if sep else target
        kind, colon, name = base.partition(":")
        if not colon or kind not in {"session", "lane"} or not name:
            raise Refusal("expected session:SESSION or a lane:LEASE@EPOCH address")
        if base in self.ambiguous:
            raise Refusal("recipient address is ambiguous")
        address = (self.sessions if kind == "session" else self.lanes).get(name)
        if address is None:
            raise Refusal("recipient is unknown, stale, or outside this local checkout")
        if (sep and epoch != address.epoch) or (not sep and base in self.reused):
            raise Refusal("recipient epoch is stale or must be supplied")
        return address

    def _owns(self, address: Address, token: str) -> bool:
        if address.agent != self.log.agent_id:
            return False
        if address.kind == "lane":
            if address.worktree and not Path.cwd().resolve().is_relative_to(
                load_path(self.log.root, address.worktree).resolve()
            ):
                return False
            if not address.process:
                return bool(address.worktree and not address.owner_session)
        if address.process:
            return bool(self.process and secrets.compare_digest(self.process, address.process))
        return bool(token and secrets.compare_digest(content_digest(token), address.verifier))

    def callers(self, selected: str = "") -> list[Address]:
        token = ENV.get("DDFLOW_SESSION_MAILBOX_TOKEN", "") or ""
        if selected:
            address = self.resolve(selected)
            if not self._owns(address, token):
                raise Refusal("caller does not own the selected address")
            return [address]
        if self.here:
            # The exact process may have opened multiple explicitly named sessions.
            # Prefer its native session ID if present and otherwise require disambiguation.
            natural = self.sessions.get(harness_session_id(self.here.session))
        else:
            natural = None
        sessions = [
            address
            for address in self.sessions.values()
            if address.target not in self.ambiguous and self._owns(address, token)
        ]
        if natural in sessions:
            sessions = [natural]
        lanes = [address for address in self.lanes.values() if self._owns(address, token)]
        return (sessions if len(sessions) == 1 else []) + lanes

    def check_close(self, sid: str) -> None:
        address = self.sessions.get(sid)
        if address and not self.callers(address.instance):
            raise Refusal("only the registered caller can close its session inbox")

    def live(self, instance: str) -> bool:
        try:
            self.resolve(instance)
        except Refusal:
            return False
        return True


def _store(log) -> LocalStore:
    return LocalStore(log.root / IB.INBOX_DIR.with_name("inbox-instances"), clock=CLOCK.wall)


def has_mailbox(log) -> bool:
    return _store(log).path(_BOOK).is_file()


def _expire(rows: dict, directory: Directory, retain_s: int) -> dict:
    now = directory.now
    for key, row in list(rows.items()):
        if row["status"] in _ACTIVE and (
            (row["deadline"] and row["deadline"] <= now) or not directory.live(row["recipient"])
        ):
            # Anchor TTL expiry at the deadline, so an idle mailbox is trimmed on its first read.
            expired_at = row["deadline"] if row["deadline"] and row["deadline"] <= now else now
            row.update(status="expired", changed=expired_at)
            row.pop("message", None)
        if retain_s and row["status"] not in _ACTIVE and now - row["changed"] > retain_s:
            del rows[key]
    return rows


def _apply(log, cfg, fn: Callable, *, write: bool = True):
    store = _store(log)
    if not write:
        directory = Directory(log, cfg)
        return fn(
            directory, _expire(store.read(_BOOK, default={}), directory, cfg.lease.inbox_retain_s)
        )

    with log_view(), log.decide_then_append(lambda: Directory(log, cfg)) as directory:
        result = None

        def update(rows):
            nonlocal result
            rows = _expire(rows, directory, cfg.lease.inbox_retain_s)
            result = fn(directory, rows)
            return rows

        store.update(_BOOK, update, default={}, mode=0o600)
        return result


def _receipt(row: dict) -> dict:
    return {key: row[key] for key in ("id", "status", "sender", "recipient", "changed", "reason")}


def _sender(directory: Directory, actor: str) -> Address:
    callers = directory.callers(actor)
    if len(callers) != 1:
        raise Refusal("select a verified caller address with --as-address; see session inbox")
    return callers[0]


def queue(
    log,
    cfg,
    target: str,
    text: str,
    *,
    actor: str = "",
    reason: str = "message",
    item: str = "",
    decision: str = "",
    key: str = "",
    ttl_s: float | None = None,
) -> tuple[dict, bool]:
    ttl = cfg.lease.inbox_ttl_s if ttl_s is None else ttl_s
    if isinstance(ttl, bool) or not math.isfinite(ttl) or ttl < 0:
        raise Refusal("message TTL must be a finite, non-negative duration")
    if max(len(target), len(key)) > IB.READ_CAP or any(char.isspace() for char in target):
        raise Refusal("the target or idempotency key is invalid or too long")
    body = IB.message_body(text, cfg.lease.inbox_max_chars)
    fingerprint = of_obj(
        [target, content_digest(text, errors="surrogatepass"), reason, item, decision, ttl_s]
    )

    def enqueue(directory: Directory, rows: dict) -> tuple[dict, bool]:
        sender = _sender(directory, actor)
        mid = of_obj([sender.instance, key or secrets.token_urlsafe()])
        if prior := rows.get(mid):
            if prior["fingerprint"] != fingerprint:
                raise Refusal("idempotency key is already bound to another request")
            return _receipt(prior), False

        now = directory.now
        row = {
            "id": mid,
            "status": "refused",
            "sender": sender.instance,
            "recipient": target,
            "fingerprint": fingerprint,
            "reason": "",
            "changed": now,
            "deadline": 0,
        }
        if len(rows) >= cfg.lease.inbox_max_receipts:
            row["reason"] = "local receipt capacity reached"
            return _receipt(row), False
        try:
            recipient = directory.resolve(target)
            row["recipient"] = recipient.instance
            if reason not in REASONS:
                raise Refusal("unknown wake reason")
            if item:
                record = directory.state.items.get(item)
                if record is None or record.removed:
                    raise Refusal("unknown item reference")
            if decision:
                record = directory.state.decisions.get(decision)
                if record is None or not record.live:
                    raise Refusal("decision reference is not a current accepted record")
            if (
                sum(
                    r["recipient"] == recipient.instance and r["status"] == "queued"
                    for r in rows.values()
                )
                >= cfg.lease.inbox_max_pending
            ):
                raise Refusal("recipient inbox is full")
        except Refusal as exc:
            row["reason"] = str(exc)
        else:
            row.update(
                status="queued",
                deadline=(now + ttl if ttl else 0),
                message=asdict(
                    IB.Message(recipient.agent, reason, body, sender.agent, item, now, id=mid)
                ),
            )
            row["decision"] = decision
        rows[mid] = row
        return _receipt(row), row["status"] == "queued"

    return _apply(log, cfg, enqueue)


def inbox(
    log,
    cfg,
    *,
    actor: str = "",
    pending_only: bool = False,
    dry_run: bool = False,
) -> tuple[list[dict], list[str]]:
    """Offer exact-instance messages and keep them readable until ack or expiry."""

    def pickup(directory: Directory, rows: dict) -> tuple[list[dict], list[str]]:
        addresses = [address.instance for address in directory.callers(actor)]
        messages = []
        for row in sorted(rows.values(), key=lambda r: (r["changed"], r["id"])):
            if row["recipient"] not in addresses or row["status"] not in _ACTIVE:
                continue
            if pending_only and row["status"] != "queued":
                continue
            if not dry_run and row["status"] == "queued":
                row.update(status="available", changed=directory.now)
                row["message"]["delivered_at"] = directory.now
                retain = cfg.lease.inbox_retain_s
                if retain:
                    deadline = directory.now + retain
                    row["deadline"] = min(row["deadline"] or deadline, deadline)
            messages.append(
                {
                    **IB.view([IB.Message(**row["message"])])[0],
                    "receipt": _receipt(row),
                    "decision": row["decision"],
                }
            )
        return messages, addresses

    return _apply(log, cfg, pickup, write=not dry_run and has_mailbox(log))


def receipt(log, cfg, mid: str, *, actor: str = "", ack: bool = False) -> dict:
    def lookup(directory: Directory, rows: dict) -> dict:
        addresses = {address.instance for address in directory.callers(actor)}
        row = rows.get(mid)
        if row is None or not addresses.intersection((row["sender"], row["recipient"])):
            raise Refusal("no receipt for this caller and message ID")
        if ack:
            if row["recipient"] not in addresses:
                raise Refusal("only the current recipient can acknowledge")
            if row["status"] not in {"available", "acknowledged"}:
                raise Refusal("message must be available before acknowledgement")
            if row["status"] == "available":
                row.update(status="acknowledged", changed=directory.now)
                row.pop("message", None)
        return _receipt(row)

    return _apply(log, cfg, lookup, write=ack)
