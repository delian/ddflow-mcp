"""The agent's final report as a searchable session note (AM-final-report-note).

When an agent completes or stops, the report it gave -- what was done, per-gate outcomes,
open items, the ids it created -- is written as a session note on its session and item,
redacted and size-capped, once per run, so `ddflow search --kind session` and `ddflow
recall` can find it. It reuses the report text `ddflow report ITEM` already renders (see
DX-agent-final-report-rounds); nothing here builds a second report."""

from __future__ import annotations

from pathlib import Path

from ..config import Config, ConfigConflict
from ..core import outcome as O
from ..services import identity as ID
from ..services import sessions as S

#: The marker a final-report note carries, so the deduplication never mistakes an unrelated
#: note (or an ordinary note with the same item) for the report.
_MARK = "[final-report]"

#: A run ends at its completion, but a released-without-completing item starts the NEXT run
#: (pause / a retry), so a release is a run-ender too: both count toward the run id, and a
#: retried release carrying a different report records a new note, not "already noted".
_TERMINAL = ("item.completed", "lease.released")

#: What building or recording the report may raise without making a completion or a release
#: look failed: the caller catches exactly these (not a bare `except Exception`), so a real
#: programming error elsewhere is not swallowed along with them.
SOFT_ERRORS = (
    OSError,
    ValueError,
    LookupError,
    TypeError,
    AttributeError,
    RuntimeError,
    ConfigConflict,
)


def record(
    repo: Path,
    item: str,
    *,
    session: str = "",
    agent: str = "",
    report_body: str = "",
) -> O.Outcome:
    """Write the report of ``item`` as a redacted, size-capped session note. `nothing` (and
    no event) for a report that could not be rendered (a crashed agent with nothing to say);
    a no-op when the run already recorded its final report (the `[final-report]` marker).

    ``report_body`` is the report text ``ddflow report ITEM`` already renders (rendered by
    the api layer and passed in: this `services` module may not import `api` above it, and
    it must not build a second report)."""
    text = report_body.strip()
    if not text:
        return O.nothing("final.report", "no report text to record", id=item)
    cfg = Config.load(repo)
    log, _who = ID.open_log(repo, cfg, agent, bind_cfg=True)
    sid, _how = S.resolve(log, session)
    evs = log.read_all()
    run = sum(1 for e in evs if e.subject == item and e.kind in _TERMINAL)
    cap = max(1, int(cfg.session.report_note_chars)) * 4  # the note cap: a few times a gate note
    # Redact the FULL text before the cap: truncating first would cut a secret at the
    # boundary and store a fragment the redactor then never matches (r-secrets).
    clean, _ = S.redact(text, cfg)
    note_text = f"{_MARK} (run {run}) {clean[:cap]}"
    clean_note, _ = S.redact(note_text, cfg)
    if any(
        e.kind == "session.note"
        and e.subject == sid
        and (e.data or {}).get("item") == item
        and (
            (
                type((e.data or {}).get("final_report_run")) is int
                and (e.data or {}).get("final_report_run") == run
            )
            or (
                "final_report_run" not in (e.data or {})
                and (e.data or {}).get("text") == clean_note
            )
        )
        for e in evs
    ):
        return O.nothing("final.report", "already noted this run", id=item)
    log.append(
        "session.note",
        sid,
        {"text": clean_note, "item": item, "final_report_run": run},
    )
    return O.ok("final.report", id=item, session=sid, chars=min(len(text), cap))
