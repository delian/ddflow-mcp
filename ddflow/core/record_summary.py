"""What a link points at, and everything added to or linked to one record.

Pure over the folded state. `ddflow show` prints it (`api/reporting/records.py`) and the
retrieval index prices it (`services/guidance/retrieve.py`), so both read ONE projection and
a show's size cannot drift from the cost the index advertises (bug B817e63ee08)."""

from __future__ import annotations

from typing import Any


def record_summary(st, rid: str) -> dict[str, Any]:
    """What a link points at, in one dict: its kind, title, state and own text."""
    if rid in st.items:
        i = st.items[rid]
        return {"kind": i.kind, "title": i.title or "", "state": i.state, "text": i.body or ""}
    if rid in st.bugs:
        b = st.bugs[rid]
        return {"kind": "bug", "title": "", "state": b.resolution or "open", "text": b.summary}
    if rid in st.lessons:
        ls = st.lessons[rid]
        return {"kind": "lesson", "title": ls.title, "state": "", "text": ls.text()}
    for kind, pool in (
        ("research", st.research),
        ("decision", st.decisions),
        ("memory", st.memories),
    ):
        if rid in pool:
            r = pool[rid]
            # `text` is a field on a memory and a METHOD on a decision: call what is callable.
            text = (
                getattr(r, "summary", "")
                or getattr(r, "text", "")
                or getattr(r, "claim", "")
                or getattr(r, "question", "")
                or ""
            )
            return {
                "kind": kind,
                "title": getattr(r, "title", "") or getattr(r, "question", "") or "",
                "state": "",
                "text": text() if callable(text) else text,
            }
    return {"kind": "", "title": "", "state": "", "text": ""}


def addenda(st, rid: str) -> dict[str, Any]:
    """Everything the log says was ADDED to, or LINKED to, one record (D-no-duplicates).

    `additions`: the verbatim `record.extended` texts, oldest first. `links`: what this
    record points at. `dismissals`: the `distinct` entries -- pairs somebody judged
    different, each with its `reason`. `linked_from`: the records that point at it --
    found by scanning every record's links for this target, because a new record filed
    `extends` / `duplicate_of` X is stored as a link ON THE NEW RECORD; State keeps no
    index under X and only `related` also writes a back-link.
    """
    mine = st.links.get(rid)
    links = []
    for x in mine.links if mine else []:
        links.append(
            {**x, **{k: v for k, v in record_summary(st, x["target"]).items() if k != "text"}}
        )
    # A `distinct` dismissal is an ANSWER about a pair, not a link, and `RecordLinks.links`
    # deliberately excludes it. It is listed here too, or the reason a pair was dismissed
    # (`ddflow link --distinct --reason`) would have no reader on any surface.
    dismissals = [
        {**x, **{k: v for k, v in record_summary(st, x["target"]).items() if k != "text"}}
        for x in (mine.dismissals if mine else [])
    ]
    out_related = {x["target"] for x in links if x["relation"] == "related"}
    inbound = []
    for src, rl in st.links.items():
        if src == rid:
            continue
        for x in rl.links:
            if x["target"] != rid:
                continue
            if x["relation"] == "related" and src in out_related:
                continue  # the back-link already listed it
            inbound.append({**x, "record": src, **record_summary(st, src)})
    inbound.sort(key=lambda x: (x["at"], x["event"], x["record"]))
    return {
        "additions": list(mine.extensions) if mine else [],
        "links": links,
        "dismissals": dismissals,
        "linked_from": inbound,
    }
