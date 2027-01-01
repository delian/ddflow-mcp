"""Split from `harness` to keep each module under the size ratchet; `harness` re-exports these names.

The last part says why `attest` found no answer (B5160f899f9): what was read, and what would count. It says
whether an answer naming the request's id is there under another question text (the payload was altered), or
that a tier-3 act takes only a typed answer. It records nothing."""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path
from typing import Any

from ...adapters import env as ENV
from ...adapters import fs
from ...adapters import platform as PLATFORM
from ...config import Config
from ...core import clock
from ...infra.store._schema import ReadOnlyError, read_only_rows
from .. import harnessreg

KILO_READ_TIMEOUT_S = 2.0
KILO_TOOL = "question"

#: A lane runs with a private HOME, so a root written ``~/...`` would name the lane's empty home
#: where the control session's transcripts are not (B5b0136c1df). The launcher hands the lane the
#: operator's home here; unset, the reader's own HOME is the operator's.
OPERATOR_HOME_ENV = "DDFLOW_OPERATOR_HOME"


def _account_home() -> str:
    """The user's home from the platform port, "" when it cannot be told (no passwd entry)."""
    try:
        return str(PLATFORM.DEFAULT.home_dir())
    except (RuntimeError, KeyError, OSError, NotImplementedError):
        return ""


def operator_home() -> str:
    """The home that a leading ``~`` in a transcript root means: the operator's, whoever reads."""
    return ENV.DEFAULT.get(OPERATOR_HOME_ENV) or ENV.DEFAULT.get("HOME") or _account_home()


def _under_home(path: str | Path, home: str) -> Path | None:
    """``path`` with a leading ``~`` (alone or before ``/``) read as ``home``; the path itself
    when it has none; None when it has one and no home is known."""
    text = str(path)
    if text == "~" or text.startswith("~/"):
        return Path(home + text[1:]) if home else None
    try:
        return Path(text).expanduser()  # `~user` forms and plain paths
    except (RuntimeError, KeyError, OSError):
        return Path(text)


def expand_root(path: str | Path) -> Path | None:
    """``path`` with a leading ``~`` read as the operator's home; None when it has one and no
    home is known (a ``~`` never silently means the working directory)."""
    return _under_home(path, operator_home())


def expand_roots(path: str | Path) -> list[Path]:
    """Every place a ``~`` root can mean: the operator's home first, then the reader's own (a
    lane's private home holds the lane's own store, which is read as well). A home that cannot
    be told is skipped, never fatal."""
    out = [p for p in (expand_root(path),) if p is not None]
    own = _under_home(path, ENV.DEFAULT.get("HOME") or _account_home())
    return out if own is None or own in out else [*out, own]


@dataclass(frozen=True)
class Attested:
    tool_use_id: str
    answer: str
    at: str
    file: str
    #: The labels beside which it was given: () when there were none, None when what the person was
    #: shown is no plain choice of one. They tell a picked label from the person's own words.
    offered: tuple[str, ...] | None = ()


def offered_labels(question: Any) -> tuple[str, ...] | None:
    """The labels a question tool was called with for one ``question`` (`Attested.offered`)."""
    if not isinstance(question, dict) or question.get("multiSelect") or question.get("multiple"):
        return None
    options = question.get("options", [])
    if not isinstance(options, list):
        return None
    found = [o.get("label") if isinstance(o, dict) else o for o in options]
    return tuple(found) if all(isinstance(x, str) for x in found) else None


@dataclass
class _Read:
    """What one command has already learned of the stores."""

    stats: dict[str, tuple[int, int]] = field(default_factory=dict)
    unreadable: set[str] = field(default_factory=set)


_READ: ContextVar[_Read | None] = ContextVar("ddflow_transcripts_read", default=None)


@contextmanager
def one_read() -> Iterator[None]:
    """For a command that re-checks many recorded answers (bug B64e4ac13f4): inside it each
    transcript is read as it was when first looked at, and a store that could not be read is
    not asked again, so its deadline is paid once and not once per answer. Nested use joins the
    outer one. Never around a wait for a new answer: that must see the file change."""
    if _READ.get() is not None:
        yield
        return
    token = _READ.set(_Read())
    try:
        yield
    finally:
        _READ.reset(token)


def _stat_key(path: str) -> tuple[int, int]:
    read = _READ.get()
    if read is None:
        return _stat_now(path)
    if path not in read.stats:
        read.stats[path] = _stat_now(path)
    return read.stats[path]


def _stat_now(path: str) -> tuple[int, int]:
    try:
        st = Path(path).stat()
    except OSError:
        return (-1, -1)  # missing/unreadable: one stable key, so a failed read is not re-fired
    return (st.st_mtime_ns, st.st_size)


def _kilo_answer(state: Any, question: str) -> str:
    """The answer text a completed Kilo `question` part holds for exactly ``question``, or ""."""
    return _kilo_reply(state, question)[0]


def _kilo_reply(state: Any, question: str) -> tuple[str, tuple[str, ...] | None]:
    """`_kilo_answer`, and the labels beside it."""
    if not isinstance(state, dict) or state.get("status") != "completed":
        return "", None
    _input = state.get("input")
    _meta = state.get("metadata")
    if not isinstance(_input, dict) or not isinstance(_meta, dict):
        return "", None  # a ``question`` part whose input/metadata is not a dict holds no answer
    questions = _input.get("questions")
    answers = _meta.get("answers")
    if not isinstance(questions, list) or not isinstance(answers, list):
        return "", None
    for i, q in enumerate(questions):
        if isinstance(q, dict) and q.get("question") == question:
            ans = answers[i] if i < len(answers) else None
            return (ans[0] if isinstance(ans, list) and len(ans) == 1 else ""), offered_labels(q)
    return "", None


def _kilo_question_parts(path: str) -> tuple[tuple[Any, ...], ...]:
    """Every `question` tool part in one Kilo transcript store, cached by the file's stat (bug
    Bdb4ef97bd5): the query used to run once per consumed ask, so listing N overrides
    re-scanned the whole store N times. The per-ask ``since`` and ``marker`` filters move to
    `scan_kilo`, so one read serves every ask. No rows when this is not a readable Kilo store
    (wrong schema, locked, missing)."""
    return _kilo_read(path) or ()


def _kilo_read(path: str) -> tuple[tuple[Any, ...], ...] | None:
    """The store's question parts, or None when it could not be read. A failure is not cached:
    it is tried again at the next call, or the next command inside `one_read`."""
    read = _READ.get()
    if read is not None and path in read.unreadable:
        return None
    try:
        return _kilo_question_parts_cached(path, *_stat_key(path))
    except ReadOnlyError:
        if read is not None:
            read.unreadable.add(path)
        return None


@cache
def _kilo_question_parts_cached(path: str, mtime_ns: int, size: int) -> tuple[tuple[Any, ...], ...]:
    rows = read_only_rows(
        Path(path),
        "SELECT id, time_created, data FROM part "
        "WHERE json_extract(data, '$.type') = 'tool' AND json_extract(data, '$.tool') = ? "
        "ORDER BY time_created ASC",
        (KILO_TOOL,),
        timeout_s=KILO_READ_TIMEOUT_S,
    )  # raises on a store it cannot read, so that failure is not cached as "no rows"
    return tuple(tuple(r) for r in rows)


def kilo_readable(path: Path) -> bool:
    """Did the scan read this store? A success is the cached one (no second query)."""
    return _kilo_read(str(path)) is not None


def scan_kilo(path: Path, question: str, marker: str, since: float) -> list[Attested]:
    """The accepted answer to exactly ``question`` in one Kilo transcript store (``marker`` is
    the ask id: every question part about it contains it). Only the harness-written `question`
    tool part counts -- its `state.metadata.answers` holds the option the person picked; text
    the agent wrote is not such a part, and a T3 act never counts (its filter wants a typed
    answer, which this is not)."""
    found: list[Attested] = []
    for pid, created, raw in _kilo_question_parts(str(path)):
        if raw is None or not isinstance(created, (int, float)) or isinstance(created, bool):
            continue  # a NULL/malformed time_created/data the SQL filter once dropped: skip, never compare
        if created < since * 1000 or marker not in raw:
            continue
        try:
            data = json.loads(raw)
        except ValueError:
            continue
        ans, offered = _kilo_reply(data.get("state"), question)
        if ans:
            at = clock.iso_at(created / 1000)
            found.append(Attested(f"kilo:{pid}", ans, at, str(path), offered))
    return found


def _root_depth(source: str, roots: Any) -> int:
    """How deep the deepest of ``roots`` holding the file ``source`` is (0: none holds it).
    One unresolvable root is skipped, never the rest."""
    best = 0
    for r in roots:
        for place in expand_roots(r):
            try:
                root = place.resolve()
                if any(src.resolve().is_relative_to(root) for src in expand_roots(source)):
                    best = max(best, len(root.parts) + 1)
            except (OSError, ValueError, RuntimeError, KeyError):
                continue  # one unresolvable place is skipped, never the other home's
    return best


def _under(source: str, roots: Any) -> bool:
    """Whether the file ``source`` lies below one of ``roots`` (symlinks resolved)."""
    return _root_depth(source, roots) > 0


def _transcript_owner(source: str) -> Any:
    """The descriptor whose `[transcripts].root` most specifically holds ``source`` (a fact
    read from the descriptors, never a name written here), or None."""
    held = [
        (_root_depth(source, h.transcripts.root), h) for h in harnessreg.load() if h.transcripts
    ]
    held = [x for x in held if x[0]]
    return max(held, key=lambda x: x[0])[1] if held else None


def _reply_owner(source: str, namespace: str, exact: bool, cfg: Config | None) -> Any:
    """The descriptor a reply proof is checked against, or None. An exact (legacy) proof names
    no harness, so the one whose root holds ``source`` is used (any transcript harness when
    only a configured dir does); a namespaced one names its harness, which must not be
    another's: a descriptor root holding the file for a different harness refuses it."""
    holder = _transcript_owner(source)
    if exact:
        if holder is None and cfg is not None and _under(source, cfg.approvals.transcript_dirs):
            return next((h for h in harnessreg.load() if h.transcripts), None)
        return holder
    named = next((h for h in harnessreg.load() if h.id == namespace and h.transcripts), None)
    return None if holder is not None and named and holder.id != named.id else named


@dataclass(frozen=True)
class Transcripts:
    """What `harness` searched for one request."""

    surfaced: str  #: the question text the payload puts to the person
    since: float  #: when the request was filed
    asked: list[str]  #: the questions with an accepted answer in the JSONL transcripts
    dbs: list[Path]  #: the Kilo stores
    places: list[str]  #: every directory and store read
    candidates: list[Path]  #: every configured or default place a store may be


def _kilo_asked(found: Transcripts) -> list[str]:
    """The questions with an accepted answer in the Kilo stores, since the request."""
    asked: list[str] = []
    for db in found.dbs:
        for _pid, created, raw in _kilo_question_parts(str(db)):
            if not isinstance(created, (int, float)) or created < found.since * 1000:
                continue
            try:
                state = json.loads(raw).get("state")
                questions = state["input"]["questions"]
                texts = [q["question"] for q in questions]
            except (ValueError, TypeError, KeyError, AttributeError):
                continue  # not a question part with answers: nothing to say about it
            asked += [t for t in texts if isinstance(t, str) and _kilo_answer(state, t)]
    return asked


def _unread(found: Transcripts) -> list[str]:
    """The places whose absence of an answer proves nothing: a file that cannot be opened (so
    discovery could not tell it is a store), or a store whose parts cannot be queried (locked,
    another schema: it reads as no rows)."""
    bad = [str(path) for path in found.candidates if fs.is_unopenable_file(path)]
    bad += [str(d) for d in found.dbs if not kilo_readable(d)]
    return list(dict.fromkeys(bad))


def unmatched(cfg: Config, row: dict[str, Any], found: Transcripts, level: int) -> str:
    """The sentence after "nothing to attest yet: " for ``row``; ``level`` is the harness's."""
    ask_id = row["id"]
    where = ", ".join(found.places) or "no directory ([approvals].transcript_dirs is empty)"
    if unread := _unread(found):
        where += f" (could not read {', '.join(unread)}: an answer there cannot be ruled out)"
    if row.get("min_level", 0) > level:  # an AskUserQuestion answer never counts for this act
        return (
            f"no typed answer to {ask_id} in the transcripts under {where}: the person types "
            f"`approve {ask_id} <first {cfg.approvals.min_digest_chars}+ digest characters>` "
            "(or `deny ...`) in their own chat; an AskUserQuestion answer does not count"
        )
    asked = [*found.asked, *_kilo_asked(found)]
    said = (
        f"an answer naming {ask_id} is there, but its question text did not match the payload"
        if any(ask_id in q and q != found.surfaced for q in asked)
        else f"no answer to {ask_id} matching the payload's question text"
    )
    return (
        f"{said}, in the transcripts under {where}: show the person what `ddflow approvals ask "
        f"{ask_id}` returns, unaltered, first"
    )
