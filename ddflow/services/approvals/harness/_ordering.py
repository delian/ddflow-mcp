"""Compare answer evidence without inferring chronology from storage names."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ._transcript import Attested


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
            return None  # a wholly undated separate store has no cross-file order
        latest_in_file = max(dated_in_file, key=lambda index: (epochs[index], index))
        if epochs[latest_in_file] < winning_time:
            if i > latest_in_file and physical.answer != hits[winning_index].answer:
                return None  # after the local dated bound: a different answer may be newest
            continue  # bounded earlier row, or an identical answer that agrees
        if i <= latest_in_file:
            if physical.file == hits[winning_index].file:
                continue  # physical row order bounded this candidate locally
            source_order = physical.file_order
            winning_order = hits[winning_index].file_order
            if source_order is None or winning_order is None or source_order >= winning_order:
                return None  # unknown or later discovery position cannot be compared
            continue  # bounded earlier row in a transcript discovered before the winner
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
