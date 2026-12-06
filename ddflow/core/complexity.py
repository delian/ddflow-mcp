"""One advisory change-size estimate for an item (D-task-size-estimate)."""

from __future__ import annotations

import re
from bisect import bisect_left
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from itertools import groupby, pairwise
from math import expm1, fsum, log1p
from operator import itemgetter
from statistics import StatisticsError, correlation
from typing import TYPE_CHECKING, Literal, TypeGuard

from . import clock

if TYPE_CHECKING:
    from .records.items import Item

CALIBRATION = "2026-11-06"
SIZE_LIMITS = (50, 150, 400, 1_000)
SIZE_LABELS = ("XS", "S", "M", "L", "XL")

# Ridge fit to log(1 + landed lines) for tasks completed before CALIBRATION.
# The coefficients describe the training sample, separate from queue or review policy.
_INTERCEPT = 4.280970426
_PLANNING_MARGIN = 1.5
_TEXT_PREFIX = 5_000
_WORD = re.compile(r"[a-z]{3,}")
_TITLE_TERMS = {
    "the": -0.144632273,
    "bug": -0.290079581,
    "fix": -0.432546641,
    "and": 0.125938267,
    "ddflow": 0.150240620,
    "with": 0.130089559,
    "test": -0.236716966,
    "gate": 0.148345545,
}
_BODY_TERMS = {
    "the": -0.026744446,
    "and": -0.137144877,
    "ddflow": -0.185841515,
    "with": 0.084575204,
    "test": -0.034481392,
    "first": 0.077148506,
    "code": 0.002091752,
    "task": 0.107462643,
}
_WEIGHTS = {
    "globs": 0.166901084,
    "areas": -0.184882374,
    "needs": 0.186858096,
    "title_length": 0.148233508,
    "body_length": 0.022860776,
    "bug_fix": -0.367435432,
    "tests": 0.158158244,
    "source": 0.520855933,
    "docs": -0.408759342,
    "wildcard": 0.529813836,
    "unscoped": 0.619322769,
    "regression": -0.113996045,
    "repro": 0.226527715,
    "title_test": -0.087292247,
}
_MAX_COEFFICIENT = 50
_MIN_MARGIN = 0.01
_MAX_MARGIN = 100
_MAX_TERMS = 128
_MAX_PREDICTED_LINES = 1_000_000_000


@dataclass(frozen=True)
class Model:
    cutoff: str
    enabled: bool
    intercept: float
    margin: float
    size_limits: tuple[int, ...]
    weights: Mapping[str, float]
    title_terms: Mapping[str, float]
    body_terms: Mapping[str, float]


DEFAULT_MODEL = Model(
    CALIBRATION,
    True,
    _INTERCEPT,
    _PLANNING_MARGIN,
    SIZE_LIMITS,
    _WEIGHTS,
    _TITLE_TERMS,
    _BODY_TERMS,
)


def _valid_coefficient(value: object) -> bool:
    return type(value) in (int, float) and -_MAX_COEFFICIENT <= value <= _MAX_COEFFICIENT


def _term_map(value: object, *, features: bool = False) -> bool:
    if not isinstance(value, Mapping) or len(value) > _MAX_TERMS:
        return False
    return all(
        isinstance(key, str)
        and (key in _WEIGHTS if features else bool(_WORD.fullmatch(key)))
        and _valid_coefficient(weight)
        for key, weight in value.items()
    )


def _valid_limits(value: object) -> bool:
    return (
        isinstance(value, list | tuple)
        and len(value) == len(SIZE_LIMITS)
        and all(valid_lines(n) for n in value)
        and all(low < high for low, high in pairwise(value))
    )


def _valid_cutoff(value: object) -> bool:
    try:
        return isinstance(value, str) and clock.parse_date(value).isoformat() == value
    except ValueError:
        return False


def model_problem(value: object) -> str:
    """Validate the optional overrides to the built-in planning model."""
    if not isinstance(value, Mapping):
        return "must be a table of planning model overrides"
    checks = {
        "cutoff": _valid_cutoff,
        "enabled": lambda val: type(val) is bool,
        "intercept": _valid_coefficient,
        "margin": lambda val: type(val) in (int, float) and _MIN_MARGIN <= val <= _MAX_MARGIN,
        "size_limits": _valid_limits,
        "weights": lambda val: _term_map(val, features=True),
        "title_terms": _term_map,
        "body_terms": _term_map,
    }
    for key, setting in value.items():
        if key not in checks or not checks[key](setting):
            return f"invalid planning model setting {key!r}"
    return ""


def configured_model(overrides: Mapping[str, object]) -> Model:
    """Resolve the already validated project model once for a view or acquisition."""
    if not overrides:
        return DEFAULT_MODEL
    model = replace(DEFAULT_MODEL, **overrides)
    return replace(model, size_limits=tuple(model.size_limits))


@dataclass(frozen=True)
class Estimate:
    lines: int
    size: str
    source: Literal["filer", "calibrated"]
    calibration: str = ""


@dataclass(frozen=True)
class Backtest:
    samples: int
    rank_correlation: float | None = None
    within_one: float | None = None
    small_samples: int = 0
    small_over_400: float | None = None


def bucket(lines: int, model: Model = DEFAULT_MODEL) -> int:
    """The zero-based size band used for planning and historical comparison."""
    return bisect_left(model.size_limits, lines)


def valid_lines(value: object) -> TypeGuard[int]:
    """An explicit estimate is a positive integer, including on the wire."""
    return type(value) is int and value > 0


def _text_weight(text: str, weights: Mapping[str, float]) -> float:
    words = set(_WORD.findall(text[:_TEXT_PREFIX]))
    return fsum(weight for word, weight in weights.items() if word in words)


def _calibrated_lines(item: Item, model: Model) -> int:
    original_title = item.title if isinstance(item.title, str) else ""
    original_body = item.body if isinstance(item.body, str) else ""
    title = original_title.lower()
    body = original_body.lower()
    globs = [glob for glob in item.globs if isinstance(glob, str)]
    areas = {glob.partition("/")[0] for glob in globs}
    features = {
        "globs": log1p(len(globs)),
        "areas": log1p(len(areas)),
        "needs": log1p(len(item.needs)),
        "title_length": log1p(len(original_title)),
        "body_length": log1p(len(original_body)),
        "bug_fix": bool(item.fixes),
        "tests": any(glob.startswith("tests/") for glob in globs),
        "source": any(not glob.startswith(("tests/", "docs/")) for glob in globs),
        "docs": any(glob.startswith("docs/") for glob in globs),
        "wildcard": any("*" in glob for glob in globs),
        "unscoped": not globs,
        "regression": "regression" in body,
        "repro": "repro" in body,
        "title_test": "test" in title,
    }
    shape = fsum(
        (model.intercept, *(weight * features[name] for name, weight in model.weights.items()))
    )
    score = shape + _text_weight(title, model.title_terms) + _text_weight(body, model.body_terms)
    ceiling = log1p(_MAX_PREDICTED_LINES / model.margin)
    return max(1, round(model.margin * expm1(min(score, ceiling))))


def estimate(
    item: Item, *, filer_lines: int | None = None, model: Model = DEFAULT_MODEL
) -> Estimate | None:
    """Use the filer estimate first, then the project model when enabled."""
    declared = item.estimate_lines if filer_lines is None else filer_lines
    if valid_lines(declared):
        return Estimate(declared, SIZE_LABELS[bucket(declared, model)], "filer")
    if not model.enabled:
        return None
    lines = _calibrated_lines(item, model)
    return Estimate(lines, SIZE_LABELS[bucket(lines, model)], "calibrated", model.cutoff)


def _ranks(values: Sequence[int]) -> list[float]:
    result = [0.0] * len(values)
    before = 0
    for _value, tied in groupby(sorted(enumerate(values), key=itemgetter(1)), key=itemgetter(1)):
        indices = [index for index, _ in tied]
        rank = before + (len(indices) + 1) / 2
        for index in indices:
            result[index] = rank
        before += len(indices)
    return result


def backtest(pairs: Sequence[tuple[int, int]], model: Model = DEFAULT_MODEL) -> Backtest:
    """Compare (estimated, landed) lines, preserving unavailable ratios."""
    if not pairs:
        return Backtest(0)
    estimated, landed = zip(*pairs, strict=True)
    try:
        rho = correlation(_ranks(estimated), _ranks(landed))
    except StatisticsError:
        rho = None
    within = sum(
        abs(bucket(predicted, model) - bucket(actual, model)) <= 1 for predicted, actual in pairs
    )
    small = [actual for predicted, actual in pairs if predicted <= SIZE_LIMITS[1]]
    return Backtest(
        len(pairs),
        rank_correlation=rho,
        within_one=within / len(pairs),
        small_samples=len(small),
        small_over_400=sum(actual > SIZE_LIMITS[2] for actual in small) / len(small)
        if small
        else None,
    )
