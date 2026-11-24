"""An upstream-change watch: its definition, how a value is read out of a source's text, how two values
compare, and the proposal a change files (P-schedule.watch). PURE: text in, values out; nothing here
fetches, runs, reads a file or a clock (`services/watches` does, through ports with fakes).

A watch is a definition (`.ddflow/watches/<id>.toml`):

    [source]                      # one of
    kind = "http"      url = "https://pypi.org/pypi/ddflow-mcp/json"
    kind = "command"   argv = ["git", "ls-remote", "--tags", "origin"]
    kind = "file"      path = "VERSION"
    read     = "json:info.version"    # text | line:N | json:a.b.0   (a closed set: no regex, no code)
    compare  = "newer"                # changed (default) | newer (a version that went up)
    interval_s = 86400                # at least [watch].min_interval_s
    proposal = "upgrade"              # upgrade | research: what the filed item is
    phase = "P-upgrades"              # optional parent of the item; tags = [...] optional

A watch NEVER installs anything. A change files ONE proposal item carrying the old and the new value,
the source and the time; the first read only records a baseline; a source that cannot be read is
UNAVAILABLE, never 'unchanged'.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any

from ..adapters.digest import content_digest

KINDS = ("http", "command", "file")
COMPARES = ("changed", "newer")
PROPOSALS = ("upgrade", "research")
MAX_ARGV = 16
MAX_TEXT = 500
MAX_LINE = 100_000
ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
_VERSION = re.compile(r"\d+")


@dataclass(frozen=True)
class Watch:
    id: str
    source: dict[str, Any]
    read: str = "text"
    compare: str = "changed"
    interval_s: int = 86_400
    proposal: str = "upgrade"
    enabled: bool = True
    phase: str = ""
    tags: tuple[str, ...] = ()
    title: str = ""

    def target(self) -> str:
        s = self.source
        return f"{s['kind']} {s.get('url') or ' '.join(s.get('argv', [])) or s.get('path', '')}"


def _text(v: Any, what: str, errors: list[str]) -> str:
    if not isinstance(v, str) or not v.strip() or len(v) > MAX_TEXT or "\n" in v:
        errors.append(f"{what} is a one-line text of at most {MAX_TEXT} characters")
        return ""
    return v.strip()


def _source(raw: Any, errors: list[str]) -> dict[str, Any]:
    if not isinstance(raw, dict) or raw.get("kind") not in KINDS:
        errors.append(f"source.kind is one of {', '.join(KINDS)}")
        return {}
    kind = raw["kind"]
    key = {"http": "url", "command": "argv", "file": "path"}[kind]
    extra = set(raw) - {"kind", key}
    if extra:
        errors.append(f"source has unknown key(s): {', '.join(sorted(extra))}")
    if kind == "command":
        argv = raw.get("argv")
        if (
            not isinstance(argv, list)
            or not 0 < len(argv) <= MAX_ARGV
            or not all(isinstance(a, str) and a and len(a) <= MAX_TEXT for a in argv)
        ):
            errors.append(
                f"source.argv is a non-empty list of at most {MAX_ARGV} strings (never a shell line)"
            )
            return {}
        return {"kind": kind, "argv": list(argv)}
    value = _text(raw.get(key), f"source.{key}", errors)
    return {"kind": kind, key: value} if value else {}


def build(wid: str, spec: dict[str, Any]) -> tuple[Watch | None, list[str]]:
    """The validated watch, or None and every reason. A misspelt key is refused, not ignored."""
    errors: list[str] = []
    if not ID.fullmatch(wid):
        errors.append(f"watch id {wid!r} is letters, digits, '.', '_' and '-'")
    known = {
        "source",
        "read",
        "compare",
        "interval_s",
        "proposal",
        "enabled",
        "phase",
        "tags",
        "title",
    }
    errors += [f"unknown field {k!r}" for k in sorted(set(spec) - known)]
    source = _source(spec.get("source"), errors)
    read = str(spec.get("read", "text"))
    if split_read(read) is None:
        errors.append("read is text, line:N or json:a.b.0")
    compare = spec.get("compare", "changed")
    if compare not in COMPARES:
        errors.append(f"compare is one of {', '.join(COMPARES)}")
    proposal = spec.get("proposal", "upgrade")
    if proposal not in PROPOSALS:
        errors.append(f"proposal is one of {', '.join(PROPOSALS)}")
    interval = spec.get("interval_s", 86_400)
    if not isinstance(interval, int) or isinstance(interval, bool) or interval < 0:
        errors.append("interval_s is a whole number of seconds")
    tags = spec.get("tags", [])
    if not isinstance(tags, list) or not all(isinstance(t, str) and t.strip() for t in tags):
        errors.append("tags is a list of non-empty strings")
    if errors:
        return None, errors
    return (
        Watch(
            wid,
            source,
            read,
            str(compare),
            int(interval),
            str(proposal),
            bool(spec.get("enabled", True)),
            str(spec.get("phase", "") or ""),
            tuple(t.strip() for t in tags),
            str(spec.get("title", "") or ""),
        ),
        [],
    )


# -- reading a value out of a source's text -------------------------------------------------------


def split_read(read: str) -> tuple[str, str] | None:
    """``(form, argument)`` of a `read` rule, or None when it is not one of the closed forms."""
    if read == "text":
        return "text", ""
    form, _sep, arg = read.partition(":")
    if form == "line" and arg.isdigit() and 1 <= int(arg) <= MAX_LINE:
        return "line", arg
    if form == "json" and arg and all(p for p in arg.split(".")) and len(arg) <= MAX_TEXT:
        return "json", arg
    return None


def extract(text: str, read: str) -> tuple[str | None, str]:
    """``(value, "")`` or ``(None, why)``: the value a watch compares, from the source's text."""
    rule = split_read(read)
    if rule is None:
        return None, f"read {read!r} is not text, line:N or json:a.b.0"
    form, arg = rule
    if form == "text":
        value = text.strip()
    elif form == "line":
        lines = text.splitlines()
        if int(arg) > len(lines):
            return None, f"the source has {len(lines)} line(s), not {arg}"
        value = lines[int(arg) - 1].strip()
    else:
        try:
            node: Any = json.loads(text)
        except ValueError:
            return None, "the source is not JSON"
        for part in arg.split("."):
            try:
                node = node[int(part)] if isinstance(node, list) else node[part]
            except (KeyError, IndexError, ValueError, TypeError):
                return None, f"json path {arg} is not in the source"
        if isinstance(node, dict | list):
            return None, f"json path {arg} is not a plain value"
        value = str(node)
    return (value, "") if value else (None, "the value is empty")


def version_key(text: str) -> tuple[int, ...] | None:
    """The numbers of a version text (`v1.12.3`, `2.0rc1` -> 2, 0, 1), or None when it has none."""
    nums = _VERSION.findall(text)
    return tuple(int(n) for n in nums[:8]) if nums else None


def digest_of(value: str) -> str:
    return content_digest(value, "sha256", length=16)


def clip(value: str, cap: int) -> str:
    return value if len(value) <= cap else value[: max(1, cap - 1)] + "…"


@dataclass(frozen=True)
class Verdict:
    """What comparing the new value with the last ok one says: ``same``, ``changed`` or ``unavailable``."""

    state: str
    reason: str = ""


def compare(old: str | None, new: str, how: str) -> Verdict:
    """No last value: a baseline (`same`, nothing to file). ``changed``: any difference. ``newer``: the
    version went UP; a value that is not a version is unavailable, never 'unchanged'."""
    if old is None:
        return Verdict("same", "baseline")
    if how == "changed":
        return Verdict("changed" if old != new else "same")
    a, b = version_key(old), version_key(new)
    if a is None or b is None:
        return Verdict("unavailable", f"{new!r} or {old!r} is not a version")
    return Verdict("changed" if b > a else "same")


@dataclass(frozen=True)
class Proposal:
    id: str
    title: str
    body: str
    tags: list[str] = field(default_factory=list)


def proposal_for(w: Watch, old: str, new: str, shown_old: str, shown_new: str, at: str) -> Proposal:
    """The item a change files: id from the new value's digest (one per value, however often seen),
    old and new value, source and time as evidence. A PROPOSAL: it asks, it never acts."""
    head = w.title or f"{w.id}"
    return Proposal(
        id=f"watch-{w.id}-{digest_of(new)[:8]}",
        title=f"{w.proposal}: {head} changed {shown_old} -> {shown_new}",
        body=(
            f"Watch `{w.id}` saw its source change (proposal kind: {w.proposal}; nothing was installed).\n\n"
            f"- old value: {shown_old}\n- new value: {shown_new}\n- source: {w.target()}\n- seen at: {at}\n"
            f"- compare: {w.compare}, read: {w.read}\n\n"
            f"Decide: act on it, or close this item."
        ),
        tags=["watch", w.proposal, *w.tags],
    )
