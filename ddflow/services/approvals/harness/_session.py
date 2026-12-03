"""Descriptor-owned SQLite session stores and their question-answer rows."""

from __future__ import annotations

import json
from dataclasses import dataclass
from functools import lru_cache
from math import isfinite
from pathlib import Path
from typing import Any

from ....config import Config
from ....core import clock
from ....infra.docindex import read_only_rows
from ... import harnessreg
from ._cache import _batch_get, _stat_key
from ._transcript import Attested, _is_sqlite, _owned_path, _resolved


@dataclass(frozen=True)
class _SessionStore:
    """A resolved SQLite store and the descriptor context needed to read and attest it."""

    harness: str
    path: Path
    question_tool: str


# The old Kilo-specific public names remain import-compatible, resolved per call through
# descriptors rather than captured as a second, stale registry at package import.


def _singleton_legacy_store() -> harnessreg.TranscriptStore | None:
    stores = harnessreg.session_stores()
    return stores[0] if len(stores) == 1 else None


def __getattr__(name: str) -> str:
    """Old constants stay lazy: importing this package reads no descriptors or stores."""
    if name not in {"KILO_DB", "KILO_TOOL"}:
        raise AttributeError(name)
    store = _singleton_legacy_store()
    if store is None:
        return ""
    return store.path if name == "KILO_DB" else store.question_tool


def _legacy_store_for_path(path: str | Path) -> harnessreg.TranscriptStore | None:
    """The unique declared store owning this actual path or configured checked filename."""
    stores = harnessreg.session_stores()
    resolved = _owned_path(path)
    if resolved is None:
        return None
    exact = [store for store in stores if _owned_path(store.path) == resolved]
    if len(exact) == 1:
        return exact[0]
    named = [
        store
        for store in stores
        if _owned_path(store.path) is not None and Path(store.path).name == resolved.name
    ]
    return named[0] if len(named) == 1 else None


def _legacy_question_tool(path: str) -> str:
    store = _legacy_store_for_path(path)
    return store.question_tool if store is not None else __getattr__("KILO_TOOL")


def _kilo_dbs(cfg: Config) -> list[Path]:
    """Legacy name for the descriptor-owned SQLite candidates (one checked path each)."""
    return [store.path for store in _session_stores(cfg)]


def _kilo_answer(state: Any, question: str) -> str:
    """Legacy name for extraction from a descriptor-declared question-tool part."""
    return _session_answer(state, question)


def _kilo_question_parts(path: str) -> tuple[tuple[Any, ...], ...]:
    """Legacy per-stat query adapter using the unique declared legacy store's generated key."""
    generation = (*_stat_key(path), *_stat_key(f"{path}-wal"))
    return _kilo_question_parts_cached(path, *generation)


def _kilo_parts_for_operation(
    path: str,
    question_tool: str,
    mtime_ns: int,
    size: int,
    ctime_ns: int,
    wal_mtime_ns: int,
    wal_size: int,
    wal_ctime_ns: int,
) -> tuple[tuple[Any, ...], ...]:
    if not question_tool:
        return ()
    return _question_parts_cached(
        path, question_tool, mtime_ns, size, ctime_ns, wal_mtime_ns, wal_size, wal_ctime_ns
    )


def _kilo_question_parts_cached(
    path: str,
    mtime_ns: int,
    size: int,
    ctime_ns: int = -1,
    wal_mtime_ns: int = -1,
    wal_size: int = -1,
    wal_ctime_ns: int = -1,
) -> tuple[tuple[Any, ...], ...]:
    """Compatibility signature; resolve the current tool BEFORE choosing the cached operation."""
    question_tool = _legacy_question_tool(path)
    try:
        return _kilo_parts_for_operation(
            path, question_tool, mtime_ns, size, ctime_ns, wal_mtime_ns, wal_size, wal_ctime_ns
        )
    except _SessionReadUnavailable:
        # The shared cache retains no failure; an unlocked retry must re-query SQLite.
        return ()


def scan_kilo(path: str | Path, question: str, marker: str, since: float) -> list[Attested]:
    """Legacy wrapper over the descriptor-owned session scanner, never a guessed second store."""
    declared = _legacy_store_for_path(path)
    if declared is None:
        return []
    store = _SessionStore(declared.harness, _resolved(declared.path), declared.question_tool)
    return scan_session_store(store, question, marker, since)


def _fallback_stores(
    cfg: Config,
    declared: tuple[harnessreg.TranscriptStore, ...],
    overridden: set[str],
    superseded_paths: set[Path],
) -> list[_SessionStore]:
    """One configured fallback for a non-superseded, non-declared checked filename."""
    declared_paths = {path for store in declared if (path := _owned_path(store.path)) is not None}
    fallback = []
    for raw in cfg.approvals.transcript_dirs:
        path = _owned_path(raw)
        if path is None or path in superseded_paths or path in declared_paths:
            continue  # superseded paths are unavailable; declared paths keep their own identity
        matching = [
            store
            for store in declared
            if _owned_path(store.path) is not None
            and store.harness not in overridden
            and Path(store.path).name == Path(raw).name
        ]
        if len(matching) == 1:
            store = matching[0]
            fallback.append(_SessionStore(store.harness, path, store.question_tool))
    return fallback


def _store_candidates(
    cfg: Config, declared: tuple[harnessreg.TranscriptStore, ...]
) -> list[_SessionStore]:
    """Declare per-harness candidates and apply configured/overridden path precedence."""
    shipped_paths = {
        store.harness: path
        for store in harnessreg.session_stores()
        if (path := _owned_path(store.path)) is not None
    }
    overridden = {
        store.harness
        for store in declared
        if store.harness in shipped_paths
        and _owned_path(store.path) != shipped_paths[store.harness]
    }
    declared_harnesses = {store.harness for store in declared}
    superseded_paths = {
        path
        for harness, path in shipped_paths.items()
        if harness in overridden or harness not in declared_harnesses
    }
    candidates = [
        _SessionStore(store.harness, path, store.question_tool)
        for store in declared
        if (path := _owned_path(store.path)) is not None
    ]
    return candidates + _fallback_stores(cfg, declared, overridden, superseded_paths)


def _session_stores(cfg: Config) -> list[_SessionStore]:
    """Resolve declared stores plus the one configured, filename-checked fallback.

    A configured SQLite file inherits storage semantics only when its checked filename belongs
    to exactly one declared store. A project override of a declared location replaces that
    harness's fallback instead of globalizing the previous absolute path. A superseded shipped
    path (moved or removed) cannot be reassigned to another declaration, and an ambiguous path
    is never read.

    Ports and adapters: ``harnessreg`` is the descriptor/data layer, this frozen record and
    resolver are service-layer values, and SQLite reads stay on the existing
    ``infra.docindex.read_only_rows`` port. Path resolution adds no new external dependency.
    """
    candidates = _store_candidates(cfg, harnessreg.session_stores(cfg.root))
    unique: dict[Path, _SessionStore | None] = {}
    for store in candidates:
        previous = unique.get(store.path, store)
        unique[store.path] = store if previous == store else None
    return [store for store in unique.values() if store is not None and _is_sqlite(store.path)]


def _session_answer(state: Any, question: str) -> str:
    """The answer a completed question-tool part holds for exactly ``question``, or ""."""
    if not isinstance(state, dict) or state.get("status") != "completed":
        return ""
    _input = state.get("input")
    _meta = state.get("metadata")
    if not isinstance(_input, dict) or not isinstance(_meta, dict):
        return ""  # a part whose input/metadata is not a dict holds no answer
    questions = _input.get("questions")
    answers = _meta.get("answers")
    if not isinstance(questions, list) or not isinstance(answers, list):
        return ""
    for i, q in enumerate(questions):
        if isinstance(q, dict) and q.get("question") == question:
            ans = answers[i] if i < len(answers) else None
            return (
                ans[0]
                if isinstance(ans, list) and len(ans) == 1 and isinstance(ans[0], str)
                else ""
            )
    return ""


class _SessionReadUnavailable(RuntimeError):
    """The adapter could not read this generation; do not cache the failed lookup as empty."""


def _question_parts(store: _SessionStore) -> tuple[tuple[Any, ...], ...]:
    """Read one store once per stat and operation, not once per consumed ask (Bdb4ef97bd5).

    Per-ask ``since`` and ``marker`` filters run after this shared read. Wrong, locked or missing
    schemas yield no rows through the read-only adapter.
    """
    path = str(store.path)
    # A WAL commit may leave the main DB's size/mtime unchanged. Include the writer's
    # generation too, and bound retained generations in a long-lived server process.
    stat_key = (*_stat_key(path), *_stat_key(f"{path}-wal"))
    return _batch_get(
        ("session", path, store.question_tool, *stat_key),
        lambda: _question_parts_cached(path, store.question_tool, *stat_key),
    )


@lru_cache(maxsize=32)
def _question_parts_cached(
    path: str,
    question_tool: str,
    mtime_ns: int,
    size: int,
    ctime_ns: int,
    wal_mtime_ns: int,
    wal_size: int,
    wal_ctime_ns: int,
) -> tuple[tuple[Any, ...], ...]:
    # Physical row order is the only tiebreak for an effective timestamp tie.
    # WITHOUT ROWID stores cannot claim that order and therefore produce no answers.
    rows = read_only_rows(
        Path(path),
        "SELECT id, time_created, data FROM part "
        "WHERE CASE WHEN json_valid(data) THEN "
        "(json_extract(data, '$.type') = 'tool' AND json_extract(data, '$.tool') = ?) "
        "ELSE 0 END "
        "ORDER BY time_created ASC, rowid ASC",
        (question_tool,),
        none_on_error=True,
    )
    if rows is None:
        raise _SessionReadUnavailable(path)
    return tuple(tuple(r) for r in rows)


_kilo_question_parts_cached.cache_info = _question_parts_cached.cache_info  # type: ignore[attr-defined]
_kilo_question_parts_cached.cache_clear = _question_parts_cached.cache_clear  # type: ignore[attr-defined]


def _session_time(created) -> str | None:
    """A finite representable epoch, or None for an uninterpretable timestamp."""
    if isinstance(created, bool) or not isinstance(created, (int, float)):
        return None
    try:
        seconds = created / 1000
        return clock.iso_at(seconds) if isfinite(seconds) else None
    except (OverflowError, ValueError, OSError):
        return None


def scan_session_store(
    store: _SessionStore, question: str, marker: str, since: float
) -> list[Attested]:
    """Answers to exactly ``question`` in a descriptor-contextual SQLite store.

    Only the declared question-tool part counts; its ``state.metadata.answers`` holds the person's
    selected option. The proof retains that descriptor's harness namespace rather than a service-
    level alias. Typed-only T3 answers never come from this scanner.
    """
    found: list[Attested] = []
    # marker remains accepted through the legacy API. A raw-JSON substring gate would reject
    # equivalent escaped encodings; exact decoded question matching below is authoritative.
    try:
        parts = _question_parts(store)
    except _SessionReadUnavailable:
        return found  # WAITING for this attempt, but the next lookup really reads SQLite again
    for ordinal, (pid, created, raw) in enumerate(parts):
        if (
            not isinstance(raw, str)
            or not isinstance(created, (int, float))
            or isinstance(created, bool)
        ):
            continue  # invalid rows are local misses, not proof or whole-store failures
        created_at = _session_time(created)
        if created_at is None or created < since * 1000:
            continue
        try:
            data = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(data, dict):
            continue
        ans = _session_answer(data.get("state"), question)
        if ans:
            found.append(
                Attested(
                    f"{store.harness}:{pid}",
                    ans,
                    created_at,
                    str(store.path),
                    channel="session",
                    order=ordinal,
                )
            )
    return found
