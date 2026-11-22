"""The harness subagent transcript as a fallback source for a lane's lost assignment (RS-transcript-directive-reader).

A harness subagent never passes through ddflow, so unless the coordinator recorded its prompt
(`ddflow lanes directive`) nothing in the log says what the lane was told. The harness did write it:
the first user record of ``<project folder>/<session>/subagents/agent-<id>.jsonl``, with an
``agent-<id>.meta.json`` beside it. This module reads that and nothing else, READ-ONLY:

* only the first ``[handoff_pack] transcript_first_bytes`` of a file are read, and only its first
  record is used (a record cut by that bound still yields its prefix, and says so);
* only the newest ``[handoff_pack] transcript_scan_max`` files are looked at;
* the text is redacted and cut at ``[handoff_pack] max_directive_bytes`` like a recorded directive;
* a lane is matched only by the harness-style identity sentence ("You are lane <lane>") or its
  ``DDFLOW_AGENT=<lane>`` declaration, never by a passing mention;
* anything missing, unreadable or corrupt is ``unavailable`` with a reason, never a guess; a
  symlink is not followed; nothing is ever written to the harness folder.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from ..config import Config
from . import harnessreg
from . import lane_directive as LD


@dataclass(frozen=True)
class Found:
    """The answer for one lane: ``ok`` with the text, or not ``ok`` with the ``reason``."""

    ok: bool
    reason: str = ""
    text: str = ""
    agent_id: str = ""
    description: str = ""
    file: str = ""
    at: str = ""
    matches: int = 0
    cut: bool = False


def unavailable(reason: str) -> Found:
    return Found(ok=False, reason=reason)


def _expand(raw: str, home: Path | None) -> Path:
    """``raw`` with a leading ``~/`` taken from ``home`` (the real home when none is given)."""
    if raw.startswith("~/"):
        return (home if home is not None else Path.home()) / raw[2:]
    return Path(raw).expanduser()


def root(cfg: Config, repo: Path | None = None, *, home: Path | None = None) -> Path | None:
    """The folder holding the harness sessions of this project: ``[handoff_pack] transcript_dir``,
    else the harness descriptors' transcript roots (``[transcripts] root``) joined with the
    repository path (every non-alphanumeric as a dash): the first that exists, else the first."""
    given = cfg.handoff_pack.transcript_dir
    if given:
        return Path(given).expanduser()
    if repo is None:
        return None
    slug = re.sub(r"[^A-Za-z0-9]", "-", str(Path(repo).resolve()))
    roots = [r for h in harnessreg.load() if h.transcripts for r in h.transcripts.root]
    cands = [_expand(r, home) / slug for r in roots]
    return next((c for c in cands if c.is_dir()), cands[0] if cands else None)


def _identity(lane: str) -> list[re.Pattern[str]]:
    name = re.escape(lane)
    end = r"(?![\w\-+@/]|\.\w)"  # a sentence-ending dot is not part of a name
    return [
        re.compile(rf"\byou are (?:the )?lane\s+{name}{end}", re.IGNORECASE),
        re.compile(rf"(?<![\w])DDFLOW_AGENT={name}{end}"),
    ]


def _trim_escape(text: str) -> str:
    """``text`` without an escape cut in half at the read bound: a lone trailing backslash or a
    ``\\u`` with fewer than four hex digits. A genuinely invalid escape is left to fail."""
    m = re.search(r"(\\+)u[0-9a-fA-F]{0,3}$", text)
    if m and len(m.group(1)) % 2 == 1:
        return text[: m.end(1) - 1]
    tail = re.search(r"\\+$", text)
    if tail and len(tail.group(0)) % 2 == 1:
        return text[:-1]
    return text


def _string_at(text: str) -> tuple[str, bool] | None:
    """The JSON string that starts at ``text[0] == '"'`` and whether it was complete; a string cut
    by the read bound yields its true prefix (never an invented character); a corrupt one, None."""
    try:
        value, _end = json.JSONDecoder().raw_decode(text)
        return str(value), True
    except ValueError:
        pass
    try:
        return str(json.loads(_trim_escape(text) + '"')), False
    except ValueError:
        return None


def _joined(content: object) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = [str(p.get("text", "")) for p in content if isinstance(p, dict)]
        return "\n".join(x for x in parts if x)
    return ""


def _partial(line: str) -> tuple[str, bool] | None:
    """The prompt out of a record cut by the read bound: the first ``"content":"`` string, or the
    first ``"text":"`` string of a parts list."""
    m = re.search(r'"content"\s*:\s*"', line) or re.search(r'"text"\s*:\s*"', line)
    if not m or '"type":"user"' not in line.replace(" ", ""):
        return None
    return _string_at(line[m.end() - 1 :])


def _whole(text: str) -> tuple[str, str, bool] | None:
    """(prompt, timestamp, True) of one complete record line; None when it is not a user record
    with text, or does not parse (a corrupt file)."""
    try:
        rec = json.loads(text)
    except ValueError:
        return None
    if not isinstance(rec, dict) or rec.get("type") != "user":
        return None
    msg = rec.get("message")
    body = _joined(msg.get("content") if isinstance(msg, dict) else None)
    return (body, str(rec.get("timestamp") or ""), True) if body else None


def first_user_record(path: Path, limit: int) -> tuple[str, str, bool] | None:
    """(text, timestamp, whole) of the file's FIRST record when it is a user record; None when the
    file is unreadable, empty, corrupt or its first record is something else. ``whole`` is False
    when the record was longer than ``limit`` and only its prefix is returned."""
    try:
        with path.open("rb") as fh:
            raw = fh.read(max(1, limit) + 1)  # one byte past the bound tells "ends exactly here"
    except OSError:
        return None
    line, nl, _rest = raw.partition(b"\n")
    if nl or len(raw) <= limit:  # the record ends inside the bound
        return _whole(line.decode("utf-8", errors="replace"))
    got = _partial(line[:limit].decode("utf-8", errors="replace"))  # cut by the bound
    return (got[0], "", False) if got and got[0] else None


def _description(path: Path) -> str:
    meta = path.with_name(path.name.removesuffix(".jsonl") + ".meta.json")
    try:
        with meta.open("rb") as fh:
            data = json.loads(fh.read(8192).decode("utf-8", errors="replace"))
    except (OSError, ValueError):
        return ""
    return (
        " ".join(str(data.get("description") or "").split())[:200] if isinstance(data, dict) else ""
    )


def _files(base: Path, scan_max: int) -> tuple[list[Path], int]:
    """The newest ``scan_max`` subagent transcripts under ``base`` and how many there are."""
    found: list[tuple[float, Path]] = []
    for p in base.glob("*/subagents/agent-*.jsonl"):
        try:
            if p.is_symlink() or not p.is_file():
                continue
            found.append((p.stat().st_mtime, p))
        except OSError:
            continue
    found.sort(key=lambda x: (x[0], x[1].name), reverse=True)
    return [p for _t, p in found[: max(1, scan_max)]], len(found)


def reader(
    cfg: Config, repo: Path | None = None, *, home: Path | None = None
) -> Callable[[str], Found]:
    """``lane -> Found``, scanning the folder once however many lanes are asked about."""
    base = root(cfg, repo, home=home)
    cache: dict[str, object] = {}

    def scan() -> list[tuple[Path, str, str, bool]] | str:
        if "scan" not in cache:
            if base is None or not base.is_dir():
                cache["scan"] = "transcript folder not found (set [handoff_pack] transcript_dir)"
            else:
                files, total = _files(base, int(cfg.handoff_pack.transcript_scan_max))
                cache["total"], cache["files"] = total, len(files)
                recs = []
                for p in files:
                    got = first_user_record(p, int(cfg.handoff_pack.transcript_first_bytes))
                    if got:
                        recs.append((p, got[0], got[1], got[2]))
                cache["scan"] = recs
        return cache["scan"]  # type: ignore[return-value]

    def find(lane: str) -> Found:
        recs = scan()
        if isinstance(recs, str):
            return unavailable(recs)
        pats = _identity(lane)
        hits = [r for r in recs if any(pt.search(r[1]) for pt in pats)]
        if not hits:
            total, seen = int(cache.get("total", 0)), int(cache.get("files", 0))
            more = f" in the newest {seen} of {total}" if total > seen else ""
            return unavailable(f"no subagent transcript names lane {lane[:80]!r}{more}")
        path, text, at, whole = hits[0]  # files are newest first
        body, cut = LD.clip(cfg, text)
        if not whole:
            body += (
                f"\n[cut: record continues past [handoff_pack] transcript_first_bytes "
                f"{cfg.handoff_pack.transcript_first_bytes}]"
            )
        aid = path.name.removeprefix("agent-").removesuffix(".jsonl")
        return Found(
            ok=True,
            text=body,
            agent_id=aid,
            description=_description(path),
            file=path.name,
            at=at,
            matches=len(hits),
            cut=cut or not whole,
        )

    return find


def find(cfg: Config, lane: str, *, repo: Path | None = None, home: Path | None = None) -> Found:
    """One lane's recorded assignment from the harness transcripts, or why it is unavailable."""
    return reader(cfg, repo, home=home)(lane)
