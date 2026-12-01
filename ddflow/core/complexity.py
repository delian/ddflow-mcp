"""One advisory change-size estimate for an item (D-task-size-estimate)."""

from __future__ import annotations

import re
from bisect import bisect_left
from collections.abc import Sequence
from dataclasses import dataclass
from itertools import groupby
from math import expm1, fsum, log1p
from operator import itemgetter
from statistics import StatisticsError, correlation
from typing import TYPE_CHECKING, Literal, TypeGuard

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


def bucket(lines: int) -> int:
    """The zero-based size band used for planning and historical comparison."""
    return bisect_left(SIZE_LIMITS, lines)


def valid_lines(value: object) -> TypeGuard[int]:
    """An explicit estimate is a positive integer, including on the wire."""
    return type(value) is int and value > 0


def _text_weight(text: str, weights: dict[str, float]) -> float:
    words = set(_WORD.findall(text[:_TEXT_PREFIX]))
    return fsum(weight for word, weight in weights.items() if word in words)


def _calibrated_lines(item: Item) -> int:
    original_title = item.title if isinstance(item.title, str) else ""
    original_body = item.body if isinstance(item.body, str) else ""
    title = original_title.lower()
    body = original_body.lower()
    globs = [glob for glob in item.globs if isinstance(glob, str)]
    areas = {glob.partition("/")[0] for glob in globs}
    shape = fsum(
        (
            _INTERCEPT,
            0.166901084 * log1p(len(globs)),
            -0.184882374 * log1p(len(areas)),
            0.186858096 * log1p(len(item.needs)),
            0.148233508 * log1p(len(original_title)),
            0.022860776 * log1p(len(original_body)),
            -0.367435432 * bool(item.fixes),
            0.158158244 * any(glob.startswith("tests/") for glob in globs),
            0.520855933 * any(not glob.startswith(("tests/", "docs/")) for glob in globs),
            -0.408759342 * any(glob.startswith("docs/") for glob in globs),
            0.529813836 * any("*" in glob for glob in globs),
            0.619322769 * (not globs),
            -0.113996045 * ("regression" in body),
            0.226527715 * ("repro" in body),
            -0.087292247 * ("test" in title),
        )
    )
    score = shape + _text_weight(title, _TITLE_TERMS) + _text_weight(body, _BODY_TERMS)
    return max(1, round(_PLANNING_MARGIN * expm1(score)))


def estimate(item: Item, *, filer_lines: int | None = None) -> Estimate:
    """Use an explicit estimate when available and otherwise the fixed calibration."""
    declared = item.estimate_lines if filer_lines is None else filer_lines
    if valid_lines(declared):
        return Estimate(declared, SIZE_LABELS[bucket(declared)], "filer")
    lines = _calibrated_lines(item)
    return Estimate(lines, SIZE_LABELS[bucket(lines)], "calibrated", CALIBRATION)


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


def backtest(pairs: Sequence[tuple[int, int]]) -> Backtest:
    """Compare (estimated, landed) lines, preserving unavailable ratios."""
    if not pairs:
        return Backtest(0)
    estimated, landed = zip(*pairs, strict=True)
    try:
        rho = correlation(_ranks(estimated), _ranks(landed))
    except StatisticsError:
        rho = None
    within = sum(abs(bucket(predicted) - bucket(actual)) <= 1 for predicted, actual in pairs)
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
