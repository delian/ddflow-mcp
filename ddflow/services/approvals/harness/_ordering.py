"""Compare answer evidence without inferring chronology from storage names."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ._transcript import Attested


def _bounded_before(
    candidate: Attested, winner: Attested, row_index: int, winner_index: int
) -> bool:
    source_order = candidate.file_order
    winning_order = winner.file_order
    return (
        row_index < winner_index
        and source_order is not None
        and winning_order is not None
        and source_order < winning_order
    )


def _latest_with_untimed_rows(
    hits: list[Attested], epochs: list[float | None], winning_time: float, winning_index: int
) -> int | None:
    """Include later untimed rows only when physical/discovery order makes them comparable."""
    latest_index = winning_index
    external_dated_tie = any(
        epochs[i] == winning_time and candidate.file != hits[winning_index].file
        for i, candidate in enumerate(hits)
    )
    for i, physical in enumerate(hits):
        if epochs[i] is not None:
            continue
        dated_in_file = [
            index
            for index, candidate in enumerate(hits)
            if candidate.file == physical.file and epochs[index] is not None
        ]
        if not dated_in_file:
            if not _bounded_before(physical, hits[winning_index], i, winning_index):
                return None
            continue  # this fully undated store is bounded before the dated winner
        latest_in_file = max(dated_in_file, key=lambda index: (epochs[index], index))
        if epochs[latest_in_file] < winning_time and (
            i <= latest_in_file or physical.answer == hits[winning_index].answer
        ):
            continue  # locally bounded old row, or an answer agreeing with the dated winner
        if i <= latest_in_file:
            if physical.file == hits[winning_index].file or _bounded_before(
                physical, hits[winning_index], i, winning_index
            ):
                continue  # physical row order or actual discovery order bounds this older row
            return None  # missing or later discovery position cannot be compared
        if latest_in_file != winning_index:
            return None  # tied dates across files do not order an unknown-time candidate
        if physical.answer != hits[winning_index].answer and external_dated_tie:
            return None  # a tied denial may be newer than this untimed approval
        latest_index = max(latest_index, i)  # latest physical row in the winning transcript
    return latest_index


def _cross_file_answer_conflict(hits: list[Attested]) -> bool:
    return len({hit.file for hit in hits}) > 1 and len({hit.answer for hit in hits}) > 1


def _latest_comparable(
    hits: list[Attested], epoch_of: Callable[[str], float | None]
) -> Attested | None:
    """Choose a comparable latest hit, or fail closed on ambiguous ordering."""
    if not hits:
        return None
    epochs = [epoch_of(hit.at) for hit in hits]
    dated = [i for i, epoch in enumerate(epochs) if epoch is not None]
    if not dated:
        return hits[-1] if not _cross_file_answer_conflict(hits) else None
    winning_time = max(epochs[i] for i in dated)
    winning_indices = [i for i in dated if epochs[i] == winning_time]
    if _cross_file_answer_conflict([hits[i] for i in winning_indices]):
        return None  # identical answers agree; different tied answers have no common order
    if len(dated) == len(hits):
        return hits[winning_indices[-1]]  # equal times retain native row/file order
    winning_index = winning_indices[-1]
    latest_index = _latest_with_untimed_rows(hits, epochs, winning_time, winning_index)
    return hits[latest_index] if latest_index is not None else None
