"""Unattended permission profiles: what an agent must allow so a pipeline does not stall.

An agent that asks before every tool call stops a pipeline the first time nobody is there
to answer. Each descriptor's ``[autonomy]`` section says how that agent is told not to ask:
``profiles`` (launch flags) and ``files`` (a settings file holding an allowlist). This module
reads that section and answers three questions, without ever guessing:

* ``verify``: will this agent prompt? ``ok``, ``incomplete`` (the allowlist lacks entries),
  ``stalls`` (the descriptor documents no unattended mode, or declares none), ``unreadable``
  (a settings file cannot be read or is not shaped as the descriptor says, so it was left
  alone) or ``unverified`` (the descriptor says nothing, or says something ddflow cannot
  check: an unknown file format or a family with no allow syntax; never the same as no).
* ``generate``: the file text that would make it ``ok``, shown as a diff, written by nobody.
* ``apply``: writes that text. Only an operator widens what an agent may do, so nothing
  here calls it; a caller must pass ``consent=True`` from a recorded operator answer.

A ``files`` value of the form ``json:<dotted.key>`` names a JSON list of allow entries; the
entry syntax is the agent's own (``ALLOW``), keyed by descriptor family.
"""

from __future__ import annotations

import difflib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..infra.fsio import Unreadable, atomic_write, read_json

STALL = "this agent will prompt for every tool call and stall an unattended pipeline"
#: The narrowest set ddflow's own pipeline needs: its MCP tools, git, the ddflow CLI and the
#: test and lint commands. Anything wider is the operator's to add.
ALLOW: dict[str, tuple[str, ...]] = {
    "claude-code": (
        "mcp__ddflow__*",
        "Bash(git *)",
        "Bash(ddflow *)",
        "Bash(uv run *)",
        "Bash(pytest *)",
        "Bash(ruff *)",
    ),
}
JSON_PREFIX = "json:"


@dataclass(frozen=True)
class Verdict:
    harness: str
    state: str  #: ok | incomplete | stalls | unreadable (also: wrongly shaped) | unverified
    detail: str
    missing: dict[str, tuple[str, ...]]  #: settings file -> entries it lacks


def wanted(h: Any) -> tuple[str, ...]:
    """The allow entries for ``h``'s family; empty when ddflow has no syntax for it."""
    return ALLOW.get(h.family, ())


def _json_files(h: Any) -> dict[str, str]:
    """settings file -> dotted key, for the ``json:`` entries of ``[autonomy].files``."""
    files = h.autonomy.files if h.autonomy else {}
    return {p: v[len(JSON_PREFIX) :] for p, v in files.items() if v.startswith(JSON_PREFIX)}


_BLOCKED = object()


def _get(doc: Any, dotted: str) -> Any:
    """The value at ``dotted``; None when absent; ``_BLOCKED`` when a part on the way is
    present but is not a table (the file is not shaped as the descriptor says)."""
    for part in dotted.split("."):
        if not isinstance(doc, dict):
            return _BLOCKED
        if part not in doc:
            return None
        doc = doc[part]
    return doc


def _put(doc: dict, dotted: str, entries: list[str]) -> None:
    parts = dotted.split(".")
    for part in parts[:-1]:
        nxt = doc.setdefault(part, {})
        if not isinstance(nxt, dict):
            raise ValueError(f"{part} is not a table")
        doc = nxt
    doc[parts[-1]] = entries


def _read(repo: Path, rel: str) -> dict | Unreadable | None:
    """The parsed settings file; None when absent; Unreadable when it cannot be parsed."""
    path = Path(repo) / rel
    if not path.is_file():
        return None
    return read_json(path)


def _missing(repo: Path, h: Any) -> dict[str, tuple[str, ...]] | str:
    """The entries each settings file lacks, or the reason one cannot be read."""
    need = wanted(h)
    out: dict[str, tuple[str, ...]] = {}
    for rel, key in _json_files(h).items():
        doc = _read(repo, rel)
        if isinstance(doc, Unreadable):
            return f"{rel} cannot be read; it was left alone"
        have = _get(doc, key) if doc else None
        if have is _BLOCKED or (have is not None and not isinstance(have, list)):
            return f"{rel}: {key} is not a list; it was left alone"
        have = have or []
        lack = tuple(e for e in need if e not in have)
        if lack:
            out[rel] = lack
    return out


def verify(repo: Path, h: Any) -> Verdict:
    """Will ``h`` prompt for the tools ddflow's pipeline uses?"""
    aut = h.autonomy
    if aut is None:
        return Verdict(
            h.id, "unverified", f"[autonomy] is not verified: cannot say whether {STALL}", {}
        )
    if aut.none:
        return Verdict(h.id, "stalls", f"documented: no unattended mode; {STALL}", {})
    if len(_json_files(h)) < len(aut.files):
        return Verdict(
            h.id, "unverified", "an [autonomy].files entry is in a format ddflow does not read", {}
        )
    if not _json_files(h):
        if not aut.profiles:
            return Verdict(h.id, "stalls", f"[autonomy] declares no profile or file; {STALL}", {})
        flags = ", ".join(f"{k} ({v})" for k, v in aut.profiles.items())
        return Verdict(h.id, "ok", f"launch flags: {flags}", {})
    if not wanted(h):
        return Verdict(h.id, "unverified", f"ddflow has no allow syntax for {h.family}", {})
    lack = _missing(repo, h)
    if isinstance(lack, str):
        return Verdict(h.id, "unreadable", lack, {})
    if lack:
        n = sum(len(v) for v in lack.values())
        return Verdict(h.id, "incomplete", f"{n} allow entr(ies) missing: {STALL}", lack)
    return Verdict(h.id, "ok", "the allowlist holds every entry ddflow needs", {})


def generate(repo: Path, h: Any) -> dict[str, tuple[str, str]]:
    """file -> (old text, new text) adding the missing entries; existing ones are kept.

    Nothing is written. A file that cannot be parsed raises ``ValueError``: rewriting it
    would drop whatever the operator was halfway through writing."""
    lack = _missing(repo, h)
    if isinstance(lack, str):
        raise ValueError(lack)
    out: dict[str, tuple[str, str]] = {}
    for rel, entries in lack.items():
        key = _json_files(h)[rel]
        path = Path(repo) / rel
        old = path.read_text(encoding="utf-8") if path.is_file() else ""
        doc = _read(repo, rel) or {}
        have = _get(doc, key)
        merged = [*(have if isinstance(have, list) else []), *entries]
        _put(doc, key, merged)
        out[rel] = (old, json.dumps(doc, indent=2) + "\n")
    return out


def diff(changes: dict[str, tuple[str, str]]) -> str:
    """The unified diff of ``generate``'s result, for the operator to read."""
    parts = []
    for rel, (old, new) in changes.items():
        parts += difflib.unified_diff(
            old.splitlines(True), new.splitlines(True), f"a/{rel}", f"b/{rel}"
        )
    return "".join(parts)


def apply(repo: Path, h: Any, consent: bool = False) -> list[str]:
    """Write ``generate``'s result; refused without ``consent`` (an operator's answer)."""
    if not consent:
        raise PermissionError("widening an agent's permissions needs the operator's consent")
    changes = generate(repo, h)
    for rel, (_, new) in changes.items():
        path = Path(repo) / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write(path, new)
    return sorted(changes)
