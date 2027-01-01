"""The evidence a `pins regenerate` approval request carries, and the `pins` document word
(PIN-request-evidence): application layer, split from `pin_files` (r-small-files)."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from ..adapters import git as G
from ..core import clock
from ..core import outcome as O
from ..services import pins as PN
from ..services import pins_cover as PC
from ..services import pins_evidence as PE
from ..services import pins_same as PS
from ..services import pins_written as PW
from ..services.approvals import policy as PO
from . import pin_vouch as PV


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


class Previews:
    """The preview of ONE request, computed at most once: the evidence lines of a filed request
    and the facts the snapshot policy rule reads are the same diff (PIN-snapshot-policy)."""

    def __init__(
        self, primary: Path, repo: Path, cfg, only: str, previewer, tick_of, names=None, agent=""
    ) -> None:
        self._args = (primary, repo, cfg, only, previewer, tick_of, names)
        self._agent = agent
        self._got: PE.Preview | None = None
        self._owed: PE.Preview | None = None
        self._change: PS.Change | None = None

    def get(self) -> PE.Preview:
        if self._got is None:
            self._got = self._compute()
        return self._got

    def owed(self) -> PE.Preview:
        """The behavioural content already in the tree with no record behind it: the approval
        would cover it too, so it is shown and counted (Bb63b008bba)."""
        if self._owed is None:
            primary, repo, _cfg, only, _p, _t, names = self._args
            self._owed = PV.owed_preview(primary, repo, self._agent, [only] if only else names)
        return self._owed

    def shown(self) -> dict[str, str | None] | None:
        """{file: digest} of the content the request showed; None when none was computed or it
        could not be, which the request said."""
        if self._got is None or self._got.unavailable or self.owed().unavailable:
            return None
        return {**self.owed().after, **self._got.after}

    def change(self) -> PS.Change | None:
        """What an approval of this request is of (`services.pins_same`), its contents kept; None
        when it could not be worked out, or there is no change."""
        prev, owed = self.get(), self.owed()
        whole = len(prev.sides) == len(prev.diffs) and len(owed.sides) == len(owed.diffs)
        if prev.unavailable or owed.unavailable or not whole or not (prev.sides or owed.sides):
            return None
        if self._change is None:
            new = {PC.named(p): pair for p, pair in prev.sides.items()}
            try:
                self._change = PS.keep(self._args[1], new, owed.sides)
            except PS.CannotCompare:
                return None
        return self._change

    def change_shown(self) -> PS.Change | None:
        """`change` of the preview a filed request showed; None when none was computed."""
        return self.change() if self._got is not None else None

    def _compute(self) -> PE.Preview:
        primary, repo, cfg, only, previewer, tick_of, names = self._args
        if not cfg.pins.evidence_preview:
            return PE.Preview(unavailable="[pins].evidence_preview is off")
        if (trusted := trusted_recipes(primary, repo, cfg)) is None:
            return PE.Preview(
                unavailable="the recipes file differs from the primary checkout's: its commands "
                "are not run before a person has decided"
            )
        return (previewer or PE.ScratchPreviewer()).preview(
            repo,
            cfg,
            only=only,
            recipes=[r for r in trusted if names is None or r.name in names],
            tick=tick_of(),
        )

    def facts(self) -> dict | None:
        """What the snapshot rule reads: the lines the regeneration would change and the files,
        or None when no diff could be computed. A binary change counts as over any budget."""
        prev, owed = self.get(), self.owed()
        if prev.unavailable or owed.unavailable:
            return None
        diffs = (*prev.diffs, *owed.diffs)
        cfg = self._args[2]
        over = cfg.pins.snapshot_max_lines + 1
        lines = sum(
            (d.added + d.removed) or (over if d.note.startswith("binary") else 0) for d in diffs
        )
        return {"changed_lines": lines, "files": list(dict.fromkeys(d.path for d in diffs))}

    def lines(self, st, agent: str) -> list[str]:
        """The request's evidence lines: the item(s) the agent holds and the diff."""
        cfg = self._args[2]
        now = clock.now_utc().timestamp()
        items = tuple(
            i.id
            for i in st.items.values()
            if i.lease is not None
            and i.lease.holder == agent
            and i.lease.live(now, cfg.lease.grace_s)
        )
        bounds = {
            "max_lines": cfg.pins.evidence_lines,
            "chars": cfg.approvals.reason_chars,
            "max_files": cfg.pins.evidence_files,
        }
        owed = self.owed()
        if owed.diffs and self.get().diffs:  # one budget for both
            rest = {k: bounds[k] - bounds[k] // 2 for k in ("max_lines", "max_files")}
            bounds |= {k: bounds[k] // 2 for k in rest}
        else:
            rest = {}
        out = PE.evidence_lines(self.get(), items=items, **bounds)
        if owed.unavailable:
            out.append(
                "  whether the tree already holds content re-recorded with no approval could not be "
                f"checked: {PE.flat(owed.unavailable, cfg.approvals.reason_chars)}"
            )
        elif owed.diffs:
            out.append(
                "  ALSO COVERED: this content is already in the tree, re-recorded with no approval "
                "on record (compared with where the branch forked)"
            )
            out += PE.diff_lines(owed, **(bounds | rest))
        if change := self.change():
            out.append(PS.line(change))
        return out


def snapshot_rule_on(cfg, approval: str) -> bool:
    """Does the standing snapshot rule get to answer this call (switched on, and the agent did
    not ask a person with `--approval request`)? Only then is the preview worth computing early."""
    return PO.PINS_SNAPSHOT_RULE_ID in cfg.approvals.policy and approval != "request"


def evidence_for(previews: Previews, st, agent: str) -> Callable[[], list[str]]:
    """The request's evidence lines, computed only when a NEW request is filed."""
    return lambda: previews.lines(st, agent)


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
