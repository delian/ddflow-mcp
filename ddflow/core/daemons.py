"""Typed projections of daemon records stored by the shared definition engine.

A :class:`DaemonRecord` is a view of a ``DefRecord`` produced by the existing
``def.*`` fold. It is neither another process table nor proof of current
liveness. Capability, owner and policy values describe what somebody recorded;
DM-record deliberately grants no permission to execute them.

This module is pure: it opens no files, starts no process and imports no adapter.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from types import MappingProxyType
from typing import Any

from .defs import DefRecord
from .sensitivity import LABEL_FIELD

SCHEMA_VERSION = 1


class DaemonKind(StrEnum):
    """Kinds shipped by the overridable ``daemon.toml`` data descriptor."""

    SCHEDULER = "scheduler"
    WATCH = "watch"
    SERVE = "serve"
    LANE_SUPERVISOR = "lane_supervisor"
    HUB_MIRROR = "hub_mirror"


class StartedBy(StrEnum):
    """The actor class a declaration attributes its start to."""

    DDFLOW = "ddflow"
    OPERATOR = "operator"


class DaemonScope(StrEnum):
    """Configuration authority scope represented by a declaration."""

    PROJECT = "project"
    USER = "user"
    SYSTEM = "system"
    ORG = "org"


class DaemonPolicy(StrEnum):
    """Policy modes reserved for DM-policy, never authorization themselves."""

    OFF = "off"
    LISTED = "listed"
    ASK = "ask"


class DaemonState(StrEnum):
    """Last recorded lifecycle state, which remains historical evidence."""

    STOPPED = "stopped"
    STARTING = "starting"
    RUNNING = "running"
    DEGRADED = "degraded"
    STOPPING = "stopping"
    FAILED = "failed"
    DETACHED = "detached"


class Capability(StrEnum):
    """Three-valued capability evidence; supported is not an execution result."""

    SUPPORTED = "supported"
    UNSUPPORTED = "unsupported"
    UNKNOWN = "unknown"


class Evidence(StrEnum):
    """The confidence an actor may claim without a live DM-lifecycle probe."""

    DECLARED = "declared"
    HISTORICAL = "historical"
    UNAVAILABLE = "unavailable"


_FIELD_NAMES = frozenset(
    {
        "kind",
        "command",
        "owner",
        "started_by",
        "supervisor",
        "scope",
        "policy",
        "state",
        "enabled",
        "job",
        "owner_epoch",
        "idempotency_key",
        "handle_ref",
        "checkpoint_ref",
        "shards",
        "native_attach",
        "subscription",
        "checkpoint",
        "evidence",
        "findings",
        "partial_errors",
        LABEL_FIELD,
        "schema_version",
    }
)


_TEXT_FIELDS = (
    "kind",
    "command",
    "owner",
    "supervisor",
    "job",
    "owner_epoch",
    "idempotency_key",
    "handle_ref",
    "checkpoint_ref",
)


def _text_values(data: Mapping[str, Any]) -> dict[str, str]:
    """Validate raw JSON text without turning nulls into meaningful commands."""
    values = {}
    for name in _TEXT_FIELDS:
        if name not in data and name in {"kind", "owner"}:
            raise ValueError(f"{name} is required")
        value = data.get(name, "")
        if not isinstance(value, str):
            raise ValueError(f"{name} must be a string")
        values[name] = value
    return values


def _string_sequence(data: Mapping[str, Any], name: str) -> tuple[str, ...]:
    """Reject a scalar string instead of exploding it into character elements."""
    value = data.get(name, ())
    if not isinstance(value, (list, tuple)) or not all(isinstance(item, str) for item in value):
        raise ValueError(f"{name} must be a sequence of strings")
    return tuple(value)


def migrate_fields(fields: Mapping[str, Any]) -> dict[str, Any]:
    """Migrate an unversioned daemon declaration to schema version 1.

    Version 1 adds only additive fields, so an unversioned record needs no
    field rewriting. Unknown older values and future versions fail explicitly
    rather than being silently accepted or downgraded. A non-mapping raw value
    is a known input error, not an incidental ``AttributeError``.
    """
    if not isinstance(fields, Mapping):
        raise TypeError("daemon fields must be a mapping")
    version = fields.get("schema_version", SCHEMA_VERSION)
    if isinstance(version, bool) or not isinstance(version, int) or version != SCHEMA_VERSION:
        raise ValueError(f"schema_version must be {SCHEMA_VERSION}; got {version!r}")
    migrated = dict(fields)
    migrated["schema_version"] = SCHEMA_VERSION
    return migrated


_ENUM_FIELDS = {
    "started_by": StartedBy,
    "scope": DaemonScope,
    "policy": DaemonPolicy,
    "state": DaemonState,
    "native_attach": Capability,
    "subscription": Capability,
    "checkpoint": Capability,
    "evidence": Evidence,
}


@dataclass(frozen=True)
class DaemonRecord:
    """One typed daemon declaration and its shared record provenance."""

    id: str
    kind: DaemonKind | str
    command: str
    owner: str
    started_by: StartedBy = StartedBy.OPERATOR
    supervisor: str = ""
    scope: DaemonScope = DaemonScope.PROJECT
    policy: DaemonPolicy = DaemonPolicy.OFF
    state: DaemonState = DaemonState.STOPPED
    enabled: bool = False
    job: str = ""
    owner_epoch: str = ""
    idempotency_key: str = ""
    handle_ref: str = ""
    checkpoint_ref: str = ""
    shards: tuple[str, ...] = ()
    native_attach: Capability = Capability.UNSUPPORTED
    subscription: Capability = Capability.UNSUPPORTED
    checkpoint: Capability = Capability.UNSUPPORTED
    evidence: Evidence = Evidence.DECLARED
    findings: tuple[str, ...] = ()
    partial_errors: tuple[str, ...] = ()
    sensitivity: str | None = None
    schema_version: int = SCHEMA_VERSION
    actor: str = field(default="", compare=False)
    provenance: Mapping[str, Any] = field(default_factory=dict, compare=False)
    history: tuple[Mapping[str, Any], ...] = field(default=(), compare=False)
    definition_status: str = field(default="active", compare=False)

    def __post_init__(self) -> None:
        """Normalize declared enums and reject malformed direct projections."""
        for name, enum_type in _ENUM_FIELDS.items():
            value = getattr(self, name)
            if not isinstance(value, enum_type):
                object.__setattr__(self, name, enum_type(value))
        for name in _TEXT_FIELDS:
            if not isinstance(getattr(self, name), str):
                raise ValueError(f"{name} must be a string")
        if self.sensitivity is not None and not isinstance(self.sensitivity, str):
            raise ValueError("sensitivity must be a string")
        if not self.kind.strip():
            raise ValueError("kind is required")
        if not self.owner.strip():
            raise ValueError("owner is required")
        if not isinstance(self.enabled, bool):
            raise ValueError("enabled must be a boolean")
        for name in ("shards", "findings", "partial_errors"):
            value = getattr(self, name)
            if not isinstance(value, tuple) or not all(isinstance(item, str) for item in value):
                raise ValueError(f"{name} must be a tuple of strings")
        if (
            isinstance(self.schema_version, bool)
            or not isinstance(self.schema_version, int)
            or self.schema_version != SCHEMA_VERSION
        ):
            raise ValueError(
                f"schema_version must be {SCHEMA_VERSION}; got {self.schema_version!r}"
            )

    @classmethod
    def from_fields(
        cls,
        rid: str,
        fields: Mapping[str, Any],
        *,
        actor: str = "",
        provenance: Mapping[str, Any] | None = None,
        history: tuple[Mapping[str, Any], ...] = (),
        definition_status: str = "active",
    ) -> DaemonRecord:
        """Build a typed declaration from field JSON, applying its migration."""
        data = migrate_fields(fields)
        if unknown := sorted(set(data) - _FIELD_NAMES):
            raise ValueError(f"unknown daemon field(s): {', '.join(unknown)}")
        text = _text_values(data)
        enabled = data.get("enabled", False)
        if not isinstance(enabled, bool):
            raise ValueError("enabled must be a boolean")
        return cls(
            id=rid,
            kind=text["kind"],
            command=text["command"],
            owner=text["owner"],
            started_by=StartedBy(data.get("started_by", StartedBy.OPERATOR)),
            supervisor=text["supervisor"],
            scope=DaemonScope(data.get("scope", DaemonScope.PROJECT)),
            policy=DaemonPolicy(data.get("policy", DaemonPolicy.OFF)),
            state=DaemonState(data.get("state", DaemonState.STOPPED)),
            enabled=enabled,
            job=text["job"],
            owner_epoch=text["owner_epoch"],
            idempotency_key=text["idempotency_key"],
            handle_ref=text["handle_ref"],
            checkpoint_ref=text["checkpoint_ref"],
            shards=_string_sequence(data, "shards"),
            native_attach=Capability(data.get("native_attach", Capability.UNSUPPORTED)),
            subscription=Capability(data.get("subscription", Capability.UNSUPPORTED)),
            checkpoint=Capability(data.get("checkpoint", Capability.UNSUPPORTED)),
            evidence=Evidence(data.get("evidence", Evidence.DECLARED)),
            findings=_string_sequence(data, "findings"),
            partial_errors=_string_sequence(data, "partial_errors"),
            sensitivity=data.get(LABEL_FIELD),
            schema_version=data["schema_version"],
            actor=actor,
            provenance=MappingProxyType(dict(provenance or {})),
            history=history,
            definition_status=definition_status,
        )

    @classmethod
    def from_def(cls, record: DefRecord) -> DaemonRecord:
        """Project one folded definition while retaining its author and history."""
        if record.kind != "daemon":
            raise ValueError(f"expected a daemon record, got {record.kind!r}")
        return cls.from_fields(
            record.id,
            record.fields,
            actor=record.by,
            provenance=record.provenance,
            history=tuple(record.history),
            definition_status=record.status,
        )

    def to_fields(self) -> dict[str, Any]:
        """Render the declaration as JSON fields accepted by the shared writer."""
        result: dict[str, Any] = {
            "kind": str(self.kind),
            "command": self.command,
            "owner": self.owner,
            "started_by": self.started_by.value,
            "supervisor": self.supervisor,
            "scope": self.scope.value,
            "policy": self.policy.value,
            "state": self.state.value,
            "enabled": self.enabled,
            "job": self.job,
            "owner_epoch": self.owner_epoch,
            "idempotency_key": self.idempotency_key,
            "handle_ref": self.handle_ref,
            "checkpoint_ref": self.checkpoint_ref,
            "shards": list(self.shards),
            "native_attach": self.native_attach.value,
            "subscription": self.subscription.value,
            "checkpoint": self.checkpoint.value,
            "evidence": self.evidence.value,
            "findings": list(self.findings),
            "partial_errors": list(self.partial_errors),
            "schema_version": self.schema_version,
        }
        if self.sensitivity is not None:
            result[LABEL_FIELD] = self.sensitivity
        return result

    def facts(
        self,
        *,
        config_enabled: bool | None = None,
        restart_max: int | None = None,
        restart_window_s: int | None = None,
    ) -> DaemonFacts:
        """Report declarations and configured policy without authorizing execution."""
        reasons = [] if self.command.strip() else ["command is missing: unavailable"]
        for name in ("native_attach", "subscription", "checkpoint"):
            capability = getattr(self, name)
            if capability is not Capability.SUPPORTED:
                reasons.append(f"{name} is {capability.value}: unavailable")
        return DaemonFacts(
            command_available=bool(self.command.strip()),
            liveness="stale_not_live",
            availability="unavailable" if reasons else "declared_only",
            launch_authorized=False,
            actor_confidence=self.evidence.value,
            enablement_intent=self.enabled and config_enabled is not False,
            configured_policy=MappingProxyType(
                {
                    "enabled": config_enabled,
                    "restart_max": restart_max,
                    "restart_window_s": restart_window_s,
                }
            ),
            reasons=tuple(reasons),
            capabilities=MappingProxyType(
                {
                    name: getattr(self, name).value
                    for name in ("native_attach", "subscription", "checkpoint")
                }
            ),
        )


@dataclass(frozen=True)
class DaemonFacts:
    """Derived, non-authoritative truth about a stored daemon declaration."""

    command_available: bool | None
    liveness: str
    availability: str
    launch_authorized: bool
    actor_confidence: str
    enablement_intent: bool | None
    configured_policy: Mapping[str, bool | int | None]
    reasons: tuple[str, ...]
    capabilities: Mapping[str, str]

    def as_dict(self) -> dict[str, Any]:
        """Render facts as JSON without leaking mapping or object references."""
        return {
            "command_available": self.command_available,
            "liveness": self.liveness,
            "availability": self.availability,
            "launch_authorized": self.launch_authorized,
            "actor_confidence": self.actor_confidence,
            "enablement_intent": self.enablement_intent,
            "configured_policy": dict(self.configured_policy),
            "reasons": list(self.reasons),
            "capabilities": dict(self.capabilities),
        }
