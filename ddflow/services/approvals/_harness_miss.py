"""Why `attest` found no answer (B5160f899f9): what was read, and what would count.

It says whether an answer naming the request's id is there under another question text (the
payload was altered), or that a tier-3 act takes only a typed answer. It records nothing."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ...adapters import fs
from ...config import Config
from ...infra.docindex import read_only_rows
from ._harness_scan import _kilo_answer, _kilo_question_parts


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


#: The columns and JSON read `_kilo_question_parts` makes; one row for an empty, readable store.
_READABLE = "SELECT count(id), count(time_created), count(json_extract(data, '$.type')) FROM part"


def _unread(found: Transcripts) -> list[str]:
    """The places whose absence of an answer proves nothing: a file that cannot be opened (so
    discovery could not tell it is a store), or a store whose parts cannot be queried (locked,
    another schema: it reads as no rows)."""
    bad = [str(path) for path in found.candidates if fs.is_unopenable_file(path)]
    bad += [str(d) for d in found.dbs if not read_only_rows(d, _READABLE)]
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
        f"{said}, in the transcripts under {where}: put `ddflow approvals ask {ask_id}` to the "
        "person with AskUserQuestion, unaltered, first"
    )
