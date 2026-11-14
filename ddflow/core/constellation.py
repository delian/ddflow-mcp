"""The constellation manifest: which sibling projects this one works with (CN-manifest).

A member is a project with a ``name``, a ``remote`` (where its repository lives), a ``role``
(what it does for the others) and a ``trust`` (how far its content is believed). A project may
sit in several constellations, so a member is identified by its constellation and its name:
``<constellation>.<name>``. This is not a super-repository: the manifest holds pointers, never
the siblings' content.

Pure: the file is read and written by `services.constellation`, the events by `api.constellation`.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

#: What a member does for the others: it publishes specs or libraries, uses them, both, or only
#: holds specifications.
ROLES = ("provider", "consumer", "both", "spec-only")
#: How far its content is believed: this team's own, the organisation's, or an outside party's.
TRUSTS = ("own", "org", "external")
#: The record kind a member is, and the keys a manifest entry may carry.
KIND = "constellation_member"
FIELDS = ("constellation", "name", "remote", "role", "trust", "notes")
#: Member names the log's private-host pass would turn into `[REDACTED:host]` once the id is
#: `<constellation>.<name>` (`core.redact.pattern._HOST`).
RESERVED = ("lan", "local", "internal")
#: A constellation or member name is an id piece: letters, digits, '_' and '-', no leading '-'
#: (never '.', the separator of the member id). `config_sections.constellation` checks with it too.
NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_-]*")
_SPACE = 0x20
#: A credential inside a committed file: ``scheme://user:secret@host`` for any scheme, and any
#: user part before the host of an http(s) or ftp address (``https://<token>@host``).
_CREDENTIAL = re.compile(
    r"^(?:[A-Za-z][A-Za-z0-9+.-]*://[^/@?#\s]*:[^/@?#\s]+@|(?:https?|ftp)://[^/@?#\s]+@)",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class Member:
    constellation: str
    name: str
    remote: str
    role: str
    trust: str
    notes: str = ""

    @property
    def id(self) -> str:
        return member_id(self.constellation, self.name)

    def fields(self) -> dict[str, Any]:
        """The record fields: every key but empty notes."""
        out = {k: getattr(self, k) for k in FIELDS}
        if not out["notes"]:
            del out["notes"]
        return out


def member_id(constellation: str, name: str) -> str:
    return f"{constellation}.{name}"


def problem(raw: Mapping[str, Any]) -> str:
    """Why ``raw`` (a manifest entry with every field present) is not a member, or ""."""
    for key in ("constellation", "name"):
        value = raw.get(key)
        if not isinstance(value, str) or not NAME.fullmatch(value):
            return (
                f"{key} {value!r} is not a name: letters, digits, '_' and '-' only "
                "(it is part of the member's id)"
            )
    if raw.get("name") in RESERVED:
        return (
            f"name {raw['name']!r} is reserved: the member id ends in it and the log would mask "
            "the id as a private host name"
        )
    remote = raw.get("remote")
    if not isinstance(remote, str) or not remote.strip():
        return "remote is required: where the project's repository lives"
    if any(c.isspace() for c in remote.strip()):
        return "remote may not hold whitespace: it is a repository address"
    if _CREDENTIAL.match(remote.strip()):
        return (
            "remote holds a credential (user:secret@host): the manifest is committed; "
            "name the repository without it"
        )
    for key, allowed in (("role", ROLES), ("trust", TRUSTS)):
        if raw.get(key) not in allowed:
            return f"{key} must be one of {', '.join(allowed)}"
    notes = raw.get("notes", "")
    if not isinstance(notes, str):
        return "notes must be text"
    if any(ord(c) < _SPACE and c != "\n" for c in remote + notes):
        return "remote and notes may not hold control characters"
    return ""


def from_table(raw: Mapping[str, Any], *, default_name: str, default_trust: str) -> Member:
    """A member from a manifest entry, with the knob defaults for a constellation or trust left
    out. Raises ValueError naming the entry and the problem."""
    if unknown := sorted(set(raw) - set(FIELDS)):
        raise ValueError(f"member {raw.get('name', '?')!r}: unknown key(s) {', '.join(unknown)}")
    full = {"constellation": default_name, "trust": default_trust, "notes": "", **raw}
    if why := problem(full):
        raise ValueError(f"member {raw.get('name', '?')!r}: {why}")
    return Member(*(str(full[k]).strip() if k != "notes" else str(full[k]) for k in FIELDS))


def render(members: list[Member]) -> str:
    """The entries as TOML text, ordered by constellation then name: one ``[[member]]`` each."""
    lines: list[str] = []
    for m in sorted(members, key=lambda m: (m.constellation, m.name)):
        lines.append("[[member]]")
        lines += [f"{k} = {_quote(getattr(m, k))}" for k in FIELDS if k != "notes" or m.notes]
        lines.append("")
    return "\n".join(lines)


def _quote(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")
    return f'"{escaped}"'
