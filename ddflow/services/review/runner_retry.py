"""The retries of `review` (split out of `runner.py`, r-small-files): a chunk lost to its own size
is halved and sent again, unless the reviewer has shown it cannot answer
(B-review-retry-exceeds-request-cut-and-truncates-2026-12-09, B1c3df6ced6), and one that came back
empty is asked again by a request that no cache has seen (B58dbd5cedf)."""

from __future__ import annotations

import dataclasses
import re
import sys
from collections.abc import Callable
from typing import Any

from ...adapters.entropy import DEFAULT as ENTROPY
from ...adapters.reviewer_clients import EMPTY
from ...core import unidiff
from .engine import parse
from .model import Reviewer
from .runner_race import _retryable

#: How often a chunk that came back empty is asked again.
_EMPTY_RETRIES = 2

#: The most requests the halving of a few lost chunks may add to a round that answered too few
#: (`Reviewer.halve_up_to`): 3 parts for each of 8.
_MOST_EXTRA = 24


def _marked(user: str, n: int) -> str:
    """``user`` with a line that makes the request a new one and asks for nothing: an endpoint that
    caches its replies gave the same empty answer to every identical retry."""
    return (
        f"{user.rstrip()}\n\n(retry {n}, {ENTROPY.token_hex()}: the last answer to this request was "
        "empty; this line changes nothing in what is asked)\n"
    )


def _retry_empty(
    rev: Reviewer,
    system: str,
    users: list[str],
    results: list[tuple[str, str]],
    started: float,
    *,
    waiting: Callable[[list[int]], None],
    **race_kw: Any,
) -> list[tuple[str, str]]:
    """``results`` with each empty answer asked for again; ``waiting`` hears which meanwhile. What
    stays empty stays not reviewed, and an error is told as the error it is. A reviewer that has
    answered nothing at all is asked once more only."""
    out = list(results)
    for n in range(1, _EMPTY_RETRIES + 1):
        lost = [
            i
            for i, (content, err) in enumerate(out)
            if not content and (not err or err.startswith(EMPTY))
        ]
        if not lost or (n > 1 and len(lost) == len(out)):
            break
        again = sys.modules[__package__]._race(
            rev,
            system,
            [_marked(users[i], n) for i in lost],
            started,
            on_tick=lambda _parts, lost=lost: waiting(lost),
            **race_kw,
        )
        for i, got in zip(lost, again, strict=True):
            out[i] = got
    return out


#: What `split_diff` keeps free beside the ``@@`` line of a hunk that it cuts.
_HUNK_SPARE = 9


def _holds_change(piece: str) -> bool:
    """Whether a hunk of ``piece`` adds or removes a line. Only below the first ``@@`` of a file: there
    ``+++ i;`` is the added line ``++ i;``, and above it the name of the file."""
    hunks = (s.partition("\n@@")[2] for s in unidiff.sections(piece))
    return any(re.search(r"(?m)\n[+-]", h) for h in hunks)  # a line of its own, not the `@@` line


def _halves(piece: str) -> list[str]:
    """``piece`` in two or three (by file, then by hunk, as `split_diff` always does), with room for the
    header that each piece of a file carries: without it a small change was cut to shreds (Bf8933b8f09).
    A piece that holds context and no change is left out, since there is nothing in it to review; so one
    piece can be the answer, smaller than the whole. [] when it does not split into parts that together carry every file header: halves missing a file
    would let the chunk count as reviewed without it (split_diff no longer drops a hunkless
    section, B779270c994; this stays as the invariant check, not as a workaround). No header at
    all is not "every header kept": there is nothing to check the halves against (roborev)."""
    _split_diff = sys.modules[__package__].split_diff

    heads = [len(s.split("\n@@ ")[0]) for s in unidiff.sections(piece)]
    marks = [len(m) for m in re.findall(r"(?m)^@@ .*\n", piece)]
    # Half of everything, and half a header and half an `@@` line more: what is cut in the middle of a
    # file, or of a hunk, carries them a second time.
    again = max(heads, default=0) // 2 + max(marks, default=0) // 2 + _HUNK_SPARE
    room = (len(piece) + 1) // 2 + again
    pieces = _split_diff(piece, max(1, min(room, len(piece) - 1)))
    headers = unidiff.headers(piece)
    if len(pieces) <= 1 or not headers or not all(any(h in p for p in pieces) for h in headers):
        return []
    changed = [p for p in pieces if "\n@@ " not in p or _holds_change(p)]
    lost = [h for h in headers if not any(h in p for p in changed)]
    kept: list[str] = []
    for p in pieces:  # a file with context only keeps one piece
        if p in changed or any(h in p for h in lost):
            kept.append(p)
            lost = [h for h in lost if h not in p]
    return kept


def _halving(rev: Reviewer, too_few: bool, rounds: int) -> tuple[Reviewer, dict[str, int]]:
    """(who is asked, the bounds) of a halving retry. When ``too_few`` chunks were answered, the few
    lost ones (`Reviewer.halve_up_to`) get one round, without copies and of `_MOST_EXTRA` requests."""
    if not too_few:
        return rev, {"rounds": rounds}
    return dataclasses.replace(rev, hedge=1), {"rounds": 1, "most": _MOST_EXTRA}


def _retry_truncated(
    rev: Reviewer,
    system: str,
    chunks: list[str],
    results: list[tuple[str, str]],
    render,
    started: float,
    *,
    rounds: int = 1,
    most: int = 0,
    partial: dict[int, list[str]] | None = None,
    pieces: dict[int, int] | None = None,
    **race_kw: Any,
) -> list[tuple[str, str]]:
    """Give a chunk that ran out of budget, or of time, on EVERY copy another go in halves.

    A reasoning model's thinking grows with the input, so a chunk lost to `TRUNCATED` or
    `DID NOT CONVERGE` is retried in halves when it splits (by file, then by hunk, as
    `split_diff` always does). One that does not split is NOT sent again: the same request
    to the same reviewer recovered almost nothing and cost a whole timeout each
    (B-review-retry-exceeds-request-cut-and-truncates-2026-12-09). A half that is lost
    again is halved in the next of at most ``max(1, rounds)`` rounds, all inside
    `total_budget_s` -- but a round in which no part came back on contract ends the
    retries: the reviewer has shown that smaller pieces do not help it (B1c3df6ced6).
    The chunk counts as reviewed only if every part comes back on contract; the parts'
    replies are joined into the chunk's one reply, so chunk counts and reports are
    unchanged. A chunk some parts of which never came back is unreviewed with the reason
    and how many parts did; the replies of the parts that did are put in ``partial[i]`` so
    their findings are kept (bug B587e607ad9: a ~4.5k-char chunk looped for 1800 s twice).
    ``pieces[i]`` gets in how many pieces chunk ``i`` (from 0) was sent again; ``render(piece, n, (k, of))`` names
    each. ``most`` (> 0) bounds the requests of a round: a chunk whose parts no longer fit stays lost.
    """
    lost = [i for i, (_c, err) in enumerate(results) if _retryable(err)]
    if not lost:
        return results
    # per chunk: its parts as [piece, content, error]
    parts: dict[int, list[list[str]]] = {i: [[chunks[i], *results[i]]] for i in lost}
    tried: set[int] = set()
    for _rnd in range(max(1, rounds)):  # below 1 is read as 1: a lost chunk gets one go
        todo, grown = _halve_lost(lost, parts, most)
        if not todo:
            break
        parts = grown
        tried.update(i for i, _k in todo)
        users = [render(parts[i][k][0], i + 1, (k + 1, len(parts[i]))) for i, k in todo]
        if pieces is not None:
            pieces.update({i: len(parts[i]) for i, _k in todo})
        _race_ = sys.modules[__package__]._race

        again = _race_(rev, system, users, started, **race_kw)
        for (i, k), (content, err) in zip(todo, again, strict=True):
            parts[i][k][1:] = [content, err]
        if not any(_answered(content, err) for content, err in again):
            break  # nothing came back: a further halving round would pay for the same wall
    return _joined(results, lost, parts, tried, partial, most)


def _answered(content: str, err: str) -> bool:
    """Did one request come back as a review: no error, and a STATUS block?"""
    return bool(not err and content and parse(content)[1])


def _halve_lost(
    lost: list[int], parts: dict[int, list[list[str]]], most: int = 0
) -> tuple[list[tuple[int, int]], dict[int, list[list[str]]]]:
    """(the (chunk, part) pairs to send, every lost chunk's parts after halving): each part
    lost to size is replaced by its halves; one that does not split, or whose halves would make
    more than ``most`` (> 0) requests, stays as it was."""
    todo: list[tuple[int, int]] = []
    grown: dict[int, list[list[str]]] = {}
    for i in lost:
        cur: list[list[str]] = []
        for piece, content, err in parts[i]:
            pieces = _halves(piece) if _retryable(err) else []
            if not pieces or 0 < most < len(todo) + len(pieces):
                cur.append([piece, content, err])
                continue
            for sub in pieces:
                todo.append((i, len(cur)))
                cur.append([sub, "", err])
        grown[i] = cur
    return todo, grown


def _joined(results, lost, parts, tried, partial, most=0) -> list[tuple[str, str]]:
    """Each lost chunk's parts joined back into one reply, or its error with what the retry
    did; the replies of the parts that did come back go to ``partial``."""
    out = list(results)
    for i in lost:
        mine = parts[i]
        good = [c for _p, c, e in mine if _answered(c, e)]
        failed = next(((c, e) for _p, c, e in mine if not _answered(c, e)), None)
        if failed is None:
            out[i] = ("\n\n".join(good), "")
            continue
        _c, err = failed
        # An empty or off-contract part has no error of its own: report the original failure.
        why = err or results[i][1]
        if i not in tried:
            fits = not _halves(mine[0][0]) or not most
            why_not = (
                "the chunk does not split" if fits else "the requests of this retry are used up"
            )
            note = f"not retried: {why_not}"
        elif len(mine) > 1 or good:
            note = f"retried in {len(mine)} part(s), {len(good)} reviewed; the rest is unreviewed"
        else:
            note = "retried, still unreviewed"
        out[i] = ("", f"{why} ({note})")
        if partial is not None and good:
            partial[i] = good
    return out


def _answered_too_few(first: list[tuple[str, str]], min_share: float) -> str:
    """Why the chunks ``first`` lost to size are NOT retried -- the reviewer answered less
    than ``min_share`` of the chunks it was sent -- or "" to retry as usual.

    The evidence (B-review-retry-exceeds-request-cut-and-truncates-2026-12-09, B1c3df6ced6):
    a reviewer whose first pass answered under half its chunks recovered 6-34% of them on
    the halving retry, for 20+ hours over a week, while one that answered most recovered
    96%. A review of ONE chunk is exempt -- its one answer is no sample of the reviewer --
    as is ``min_share`` <= 0 (always retry). The chunks stay NOT reviewed, with why."""
    lost = [k for k, (_c, err) in enumerate(first) if _retryable(err)]
    if min_share <= 0 or len(first) <= 1 or not lost:
        return ""
    answered = sum(1 for content, err in first if _answered(content, err))
    if answered / len(first) >= min_share:
        return ""
    return (
        f"not retried: the reviewer answered {answered} of {len(first)} chunk(s) on its "
        f"first pass, below [review].retry_min_answered {min_share:g}, so it is dropped for "
        "this round"
    )


def _not_retried(
    first: list[tuple[str, str]], why: str, say: Callable[[str], None], who: str
) -> list[tuple[str, str]]:
    """``first`` with ``why`` on every chunk lost to size, said once for the reviewer."""
    lost = sum(1 for _c, err in first if _retryable(err))
    say(f"  [{who}] {lost} chunk(s) lost to size are {why}")
    return [(c, f"{err} ({why})" if _retryable(err) else err) for c, err in first]
