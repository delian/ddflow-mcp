"""Shared bounds for the engines: limits, dotted-path validation, ReDoS-safe regexes.

Python's ``re`` has no timeout, so safety is by construction: a pattern is refused when it
can backtrack exponentially (a repeat of something that itself repeats or branches, or a
back-reference), and the text a pattern sees is length-capped.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from functools import lru_cache
from re import _constants as _c  # type: ignore[attr-defined]
from re import _parser as _p  # type: ignore[attr-defined]


class EngineError(ValueError):
    """A descriptor rule or an input an engine refuses; the message says which and why."""


@dataclass(frozen=True)
class Limits:
    """Every bound an engine applies. Defaults are the shipped values; callers pass their own."""

    max_line_chars: int = 65536  #: a longer stream or transcript line is skipped
    max_value_chars: int = 8192  #: a longer extracted string is cut
    max_pattern_chars: int = 200
    max_match_chars: int = 2048  #: the text a regex sees (the head of the input)
    max_repeat: int = 256  #: the largest explicit {m,n} bound
    max_wide_repeats: int = 2  #: variable repeats (* + {m,n}) per pattern: bounds polynomial cost
    max_optional: int = 8  #: ? and | per pattern: bounds 2^n cost
    max_path_parts: int = 16
    max_rules: int = 64
    max_expand: int = 64  #: nested tool calls one stream line may add
    max_result_depth: int = 6  #: how deep a nested call's result is looked for
    max_argv: int = 128
    probe_timeout_s: float = 10.0
    probe_output_bytes: int = 65536


DEFAULT = Limits()
_PATH_PART = re.compile(r"[A-Za-z0-9_-]{1,64}")
_REPEATS = (_c.MAX_REPEAT, _c.MIN_REPEAT, getattr(_c, "POSSESSIVE_REPEAT", _c.MAX_REPEAT))


def check_path(path: object, where: str, limits: Limits = DEFAULT) -> str:
    """A dotted path (``a.b.0``) of plain key names; anything else is refused."""
    if not isinstance(path, str) or not path:
        raise EngineError(f"{where}: a path is a non-empty string")
    if path.count(".") >= limits.max_path_parts:
        raise EngineError(f"{where}: more than {limits.max_path_parts} path parts")
    parts = path.split(".")
    if len(parts) > limits.max_path_parts or not all(_PATH_PART.fullmatch(p) for p in parts):
        raise EngineError(
            f"{where}: bad path {path[:60]!r} (dotted names of [A-Za-z0-9_-], at most "
            f"{limits.max_path_parts} parts)"
        )
    return path


def _children(op, av):
    if op in _REPEATS:
        return [av[2]]
    if op is _c.SUBPATTERN:
        return [av[3]]
    if op is _c.BRANCH:
        return list(av[1])
    if op in (_c.ASSERT, _c.ASSERT_NOT):
        return [av[-1]]
    if op is _c.GROUPREF_EXISTS:
        return [s for s in av[1:] if s]
    if hasattr(_c, "ATOMIC_GROUP") and op is _c.ATOMIC_GROUP:
        return [av]
    return []


def _variable(sub) -> bool:
    """True when ``sub`` holds a branch or a repeat whose count is not fixed."""
    for op, av in sub:
        if op is _c.BRANCH or (op in _REPEATS and av[0] != av[1]):
            return True
        if any(_variable(c) for c in _children(op, av)):
            return True
    return False


def _audit(sub, limits: Limits, tally: dict[str, int]) -> None:
    for op, av in sub:
        if op in (_c.GROUPREF, _c.GROUPREF_EXISTS):
            raise EngineError("back-references are not allowed")
        if op in (_c.ASSERT, _c.ASSERT_NOT) and _variable(av[1]):
            raise EngineError("a lookaround holding a variable repeat or branch")
        if op is _c.BRANCH:
            tally["narrow"] += len(av[1])  # one per alternative
        if op in _REPEATS:
            lo, hi, body = av
            if max(lo, 0 if hi == _c.MAXREPEAT else hi) > limits.max_repeat:
                raise EngineError(f"a repeat bound above {limits.max_repeat}")
            if hi > 1 and _variable(body):
                raise EngineError("a repeat of a repeat or branch can backtrack exponentially")
            if lo != hi:
                tally["wide" if hi > 1 else "narrow"] += 1
        for child in _children(op, av):
            _audit(child, limits, tally)


@lru_cache(maxsize=512)
def _compile(pattern: str, limits: Limits) -> re.Pattern[str]:
    tally = {"wide": 0, "narrow": 0}
    try:
        _audit(_p.parse(pattern), limits, tally)
        if tally["wide"] > limits.max_wide_repeats:
            raise EngineError(
                f"more than {limits.max_wide_repeats} variable-length repeats (* + {{m,n}})"
            )
        if tally["narrow"] > limits.max_optional:
            raise EngineError(f"more than {limits.max_optional} optional parts (? and |)")
        return re.compile(pattern)
    except EngineError as exc:
        raise EngineError(f"unsafe pattern {pattern[:60]!r}: {exc}") from None
    except (re.error, RecursionError, OverflowError) as exc:
        raise EngineError(f"bad pattern {pattern[:60]!r}: {exc}") from None


def safe_regex(pattern: object, limits: Limits = DEFAULT) -> re.Pattern[str]:
    """Compile ``pattern`` only when it passes the audit; ``EngineError`` otherwise."""
    if not isinstance(pattern, str) or not pattern:
        raise EngineError("a pattern is a non-empty string")
    if len(pattern) > limits.max_pattern_chars:
        raise EngineError(f"pattern longer than {limits.max_pattern_chars} characters")
    return _compile(pattern, limits)


def search(rx: re.Pattern[str], text: str, limits: Limits = DEFAULT) -> re.Match[str] | None:
    """``rx.search`` over the head of ``text`` only (the cap bounds the work)."""
    return rx.search(text[: limits.max_match_chars])


def no_constant(name: str):
    """``json.loads(parse_constant=...)``: NaN and Infinity are not JSON."""
    raise ValueError(f"{name} is not JSON")


def finite_float(text: str) -> float:
    """``json.loads(parse_float=...)``: 1e999 overflows to infinity, which is not JSON data."""
    value = float(text)
    if not math.isfinite(value):
        raise ValueError(f"{text} overflows")
    return value


def clip(value: object, limits: Limits = DEFAULT) -> str | int | float | bool | None:
    """A scalar from untrusted JSON, or None; strings are cut to the cap."""
    if isinstance(value, str):
        return value[: limits.max_value_chars]
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if isinstance(value, (bool, int, float)):
        return value
    return None


def expect_keys(table: object, allowed: set[str], where: str) -> dict:
    if not isinstance(table, dict):
        raise EngineError(f"{where}: expected a table")
    extra = set(table) - allowed
    if extra:
        raise EngineError(
            f"{where}: unknown key(s) {sorted(extra, key=str)}; allowed {sorted(allowed)}"
        )
    return table
