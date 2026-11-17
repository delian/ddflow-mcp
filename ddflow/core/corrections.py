"""The audit trail of corrected records, read from the folded state (REC-show-corrected-fields).

Pure: it only reads `State.corrections`, so every api module that shows a record can use it
without importing the reporting package (which imports them back)."""

from __future__ import annotations

from typing import Any


def corrections(st, kind: str, rid: str) -> list[dict[str, Any]]:
    """The `record.corrected` audit entries of one record, oldest first: who, when, why and
    each field named, with a digest of the old/new value only where the writer asked for one
    (never after a `--secret` correction). Empty when none."""
    return [
        {
            "at": c["at"],
            "by": c["by"],
            "reason": c["reason"],
            "fields": [dict(f) for f in c["fields"]],
        }
        for c in st.corrections.get(f"{kind}:{rid}", [])
    ]


def corrected(st, kind: str, rid: str) -> dict[str, Any]:
    """The additive `show` field of a corrected record: `corrections`, every one in order.
    Absent when there is none, so an uncorrected record reads exactly as it did."""
    found = corrections(st, kind, rid)
    return {"corrections": found} if found else {}
