"""The agent's final report as a searchable session note (AM-final-report-note).

When an agent completes or stops, the report it gave -- what was done, per-gate outcomes,
open items, the ids it created -- is written as a session note on its session and item,
redacted and size-capped, once per run, so `ddflow search --kind session` and `ddflow
recall` can find it. It reuses the report text `ddflow report ITEM` already renders (see
DX-agent-final-report-rounds); nothing here builds a second report."""

from __future__ import annotations

from pathlib import Path

from ..config import Config
from ..core import outcome as O
from ..core.model import fold
from ..services import identity as ID
from ..services import prompts as P
from ..services import report as R
from ..services import report_render as RT
from ..services import sessions as S

#: The marker a final-report note carries, so the deduplication never mistakes an unrelated
#: note (or an ordinary note with the same item) for the report.
_MARK = "[final-report]"

#: A run ends at its completion, but a released-without-completing item starts the NEXT run
#: (pause / a retry), so a release is a run-ender too: both count toward the run id, and a
#: retried release carrying a different report records a new note, not "already noted".
_TERMINAL = ("item.completed", "lease.released")


def _report(repo: Path, cfg: Config, log, item: str, agent: str) -> O.Outcome:
    """The report text ``ddflow report ITEM`` renders (DX-agent-final-report-rounds), built
    from the same `services.report` and `services.report_render` pieces `api.report.item_report`
    uses -- reused, not a second report built here. The pieces are imported here, in
    `services`, because a `services` module may not import `api` above it (test_layering)."""
    st = fold(log.read_all(), strict=False)
    data = R.collect(repo, log.read_all(), st, cfg, item, "")
    if data is None:
        return O.failed("report", f"no item {item!r}: `ddflow list` shows the ids", text="")
    try:
        text = RT.render(
            P.resolve("agent_report", repo, P.overrides_from(cfg)),
            data,
            cfg.session.report_test_files,
        )
    except P.TemplateError as exc:
        return O.failed("report", str(exc), text="")
    return O.ok("report", text=text, **data)


def record(repo: Path, item: str, *, session: str = "", agent: str = "") -> O.Outcome:
    """Write the report of ``item`` as a redacted, size-capped session note. `nothing` (and
    no event) for a report that could not be rendered (a crashed agent with nothing to say);
    a no-op when the run already recorded its final report (the `[final-report]` marker)."""
    # `Config` then the log, as `api._base._load_fresh` does -- re-derived here so this
    # `services` module never imports the `api` layer.
    cfg = Config.load(repo)
    log, _who = ID.open_log(repo, cfg, agent, bind_cfg=True)
    out = _report(repo, cfg, log, item, agent)
    if out.exit:
        return out
    text = (out.data.get("text") or "").strip()
    if not text:
        return O.nothing("final.report", "no report text to record", id=item)
    sid, _how = S.resolve(log, session)
    evs = log.read_all()
    run = sum(1 for e in evs if e.subject == item and e.kind in _TERMINAL)
    cap = max(1, int(cfg.session.report_note_chars)) * 4  # the note cap: a few times a gate note
    # Redact the FULL text before the cap: truncating first would cut a secret at the
    # boundary and store a fragment the redactor then never matches (r-secrets).
    clean, _ = S.redact(text, cfg)
    note_text = f"{_MARK} (run {run}) {clean[:cap]}"
    if any(
        e.kind == "session.note"
        and e.subject == sid
        and (e.data or {}).get("item") == item
        and str((e.data or {}).get("text", "")).startswith(f"{_MARK} (run {run})")
        for e in evs
    ):
        return O.nothing("final.report", "already noted this run", id=item)
    S.note(log, cfg, sid, note_text, item=item)
    return O.ok("final.report", id=item, session=sid, chars=min(len(text), cap))
