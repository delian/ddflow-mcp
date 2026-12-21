"""The evidence a `pins regenerate` approval request carries, and the `pins` document word
(PIN-request-evidence): application layer, split from `pin_files` (r-small-files)."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from ..adapters import git as G
from ..core import clock
from ..core import outcome as O
from ..services import pins as PN
from ..services import pins_evidence as PE
from ..services import pins_written as PW


def pins_document(a) -> str:
    """The `pins` verb a call names: its ``document`` word, or `regenerate` when only the
    regeneration's own options (``--only``/``--all``/``--check``-with-``--only``) are given
    (B46ec2dd418: `pins --only NAME` was a bare usage error)."""
    doc = (a.get("document") if hasattr(a, "get") else getattr(a, "document", "")) or ""
    only = (a.get("only") if hasattr(a, "get") else getattr(a, "only", "")) or ""
    every = (a.get("all") if hasattr(a, "get") else getattr(a, "all", False)) or False
    return doc or ("regenerate" if only or every else "")


def pins_no_document() -> O.Outcome:
    """The refusal for `pins` with neither a document nor a regeneration option: one text for
    the command line and the MCP tool."""
    return O.failed(
        "pins",
        "name an instruction file (which text of it a test pins), or `regenerate` "
        "(re-record stale pin files; `--only NAME` alone also means it)",
    )


def evidence_for(
    primary: Path, repo: Path, cfg, st, agent: str, only: str, previewer, tick_of, names=None
) -> Callable[[], list[str]]:
    """The request's evidence lines, computed only when a NEW request is filed: the item(s) the
    agent holds and the diff the regeneration would write (PIN-request-evidence)."""

    def lines() -> list[str]:
        now = clock.now_utc().timestamp()
        items = tuple(
            i.id
            for i in st.items.values()
            if i.lease is not None
            and i.lease.holder == agent
            and i.lease.live(now, cfg.lease.grace_s)
        )
        if not cfg.pins.evidence_preview:
            prev = PE.Preview(unavailable="[pins].evidence_preview is off")
        elif (trusted := trusted_recipes(primary, repo, cfg)) is None:
            prev = PE.Preview(
                unavailable="the recipes file differs from the primary checkout's: its commands "
                "are not run before a person has decided"
            )
        else:
            prev = (previewer or PE.ScratchPreviewer()).preview(
                repo,
                cfg,
                only=only,
                recipes=[r for r in trusted if names is None or r.name in names],
                tick=tick_of(),
            )
        return PE.evidence_lines(
            prev,
            items=items,
            max_lines=cfg.pins.evidence_lines,
            chars=cfg.approvals.reason_chars,
            max_files=cfg.pins.evidence_files,
        )

    return lines


def trusted_recipes(primary: Path, repo: Path, cfg):
    """The recipes ``repo`` shares with the primary checkout, loaded ONCE (so the very objects
    checked are the ones the preview runs), or None when they differ or the file is modified.
    The preview runs recipe commands before anyone has consented, so only commands the trusted
    checkout already defines are run (the rule `_recipe_untouched` applies to the standing rule)."""
    try:
        mine = PN.load_recipes(repo, cfg)
        trusted = PN.load_recipes(primary, cfg)
    except ValueError:
        return None
    dirty = G.status(repo, cfg.pins.recipes_file)
    return mine if mine == trusted and dirty == [] else None


def approval_snapshot(
    repo: Path, cfg, *, only: str, before: dict[str, str | None]
) -> dict[str, str | None]:
    """The snapshot a `pins.regenerate` approval binds: the ``only`` recipe's own files when
    ``only`` names one (re-recording ANOTHER recipe then leaves this approval valid — B0609df6367),
    else the whole pin-file set a bare regenerate re-records. ``before`` is that whole set as
    recorded by the caller, kept verbatim for a bare run so a hand-filed request and the door
    agree byte for byte; the recipe's own files are re-snapshotted here for a named one."""
    if not only:
        return before
    try:
        chosen = next((r for r in PN.load_recipes(repo, cfg) if r.name == only), None)
    except ValueError:
        chosen = None
    return PW.snapshot(repo, chosen.files) if chosen is not None else before


def recipe_untouched(primary: Path, repo: Path, cfg, only: str) -> bool:
    """Is recipe ``only`` here the primary checkout's own definition, and the recipes file
    unmodified in ``repo``? The standing rule `pins_regenerate` answers only for a recipe whose
    commands the agent has not edited (a changed `regen` runs whatever it says)."""
    try:
        mine = {r.name: r for r in PN.load_recipes(repo, cfg)}.get(only)
        trusted = {r.name: r for r in PN.load_recipes(primary, cfg)}.get(only)
    except ValueError:
        return False
    return mine is not None and mine == trusted and G.status(repo, cfg.pins.recipes_file) == []
