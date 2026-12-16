"""`cleanup`'s forced half: say what a tree would lose, then remove it on `--force`
(CLN-force-any-worktree). `api.operations.cleanup` routes here; the rules are in
`services/cleanup/force.py`.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..core import outcome as O
from ..core.model import fold
from ..services.cleanup import force as CF
from ..services.cleanup import loss as LS
from ._base import _load

KIND = "cleanup"
#: Rows the sweep never looks at: someone's, or ci's own to prune.
_NOT_OURS = ("scratch", "held", "adopted", "stranded")


def _callers(called_from: Path | None) -> tuple[Path | None, ...]:
    try:
        return (called_from, Path.cwd())
    except OSError:
        return (called_from,)


def hint(loss: LS.Loss, label: str) -> str:
    """The next call for a tree `--apply` leaves alone, by who may make it."""
    if loss.verdict == LS.FORCE:
        return f"to remove it (moved whole into the salvage folder): {CF.command(label)}"
    if loss.verdict == LS.APPROVAL:
        return (
            f"only the operator gives this up: {CF.command(label, approval=True)} asks them in "
            f"chat, then the same with `--approval <id>` removes it (moved whole into the "
            f"salvage folder)"
        )
    if loss.verdict == LS.REFUSED:
        return "stays, whatever is passed: " + "; ".join(loss.blockers)
    return ""


def annotate(repo: Path, cfg: Any, state: Any, plan: Any, called_from: Path | None) -> None:
    """Fill each tree row of the report with what a forced removal would lose and the call
    that makes it. Reads only. A row `--apply` handles, and one that is not ours, is left."""
    callers = _callers(called_from)
    for t in plan.trees:
        if t.kind in _NOT_OURS or not t.path:
            continue
        target = CF.Target(Path(t.path), t.branch, state.items.get(t.item) if t.item else None)
        loss = CF.measure(repo, cfg, state, target, callers=callers)
        if not loss.needs_force:
            continue  # nothing held back: `--apply` removes it
        t.holds, t.force, t.force_hint = loss.lines(), loss.verdict, hint(loss, target.label)


def sweep(
    repo: Path, cfg: Any, log: Any, state: Any, plan: Any, *, agent: str, called_from: Path | None
) -> tuple[list[str], list[str]]:
    """`cleanup --force` with no item: every tree an agent may force goes, deepest first (a
    nested tree before the one it sits in); the rest are named with their next call.
    (lines, failures): a removal that was tried and FAILED is in both."""
    callers = _callers(called_from)
    done: list[str] = []
    failures: list[str] = []
    rows = [t for t in plan.trees if t.kind not in _NOT_OURS and t.path]
    for t in sorted(rows, key=lambda t: -len(Path(t.path).parts)):
        target = CF.Target(Path(t.path), t.branch, state.items.get(t.item) if t.item else None)
        loss = CF.measure(repo, cfg, state, target, callers=callers)
        if not loss.needs_force:
            continue  # nothing held back: `--apply` removes it
        if loss.verdict == LS.REFUSED:
            done.append(f"kept {t.name}: " + "; ".join(loss.blockers))
            continue
        # an approval is of ONE tree: the sweep passes none, so an agent is refused here
        got = CF.force(repo, cfg, log, state, target, agent=agent, callers=callers)
        if got.removed:
            done.append(got.why)
        elif loss.verdict == LS.APPROVAL and got.outcome == CF.REFUSED:
            done.append(f"kept {t.name}: {hint(loss, target.label)}")
        else:
            done.append(f"kept {t.name}: {got.why}")
            if got.outcome == CF.FAILED:
                failures.append(f"{t.name}: {got.why}")
        if got.removed:
            t.kind, t.action, t.done = "removed", "", got.why
            t.holds, t.force, t.force_hint = [], "", ""
    return done, failures


def item(
    repo: Path,
    label: str,
    *,
    force: bool,
    approval: str = "",
    called_from: Path | None = None,
    agent: str = "",
) -> O.Outcome:
    """One tree, named by its item (or by its directory name when no item claims it): the
    report of what it would lose, or with ``force`` its removal."""
    log, cfg, _ = _load(repo, agent)
    state = fold(log.read_all(), strict=False)
    data: dict[str, Any] = {"item": label, "performed": [], "trees": [], "forced": force}
    target = CF.target_of(repo, cfg, state, label)
    if target is None:
        return O.refused(
            KIND, f"Unknown item {label}: no item and no ddflow worktree has that name.", **data
        )
    if target.tree is None:
        return O.nothing(KIND, f"No worktree of {label} remains: nothing to remove.", **data)
    if not target.tree.exists() and not target.tree.is_symlink():
        if not force or target.item is None or not target.item.worktree:
            return O.nothing(KIND, f"No worktree of {label} remains: nothing to remove.", **data)
        # gone from its path, still recorded: an earlier removal could not write its record
        return _answer(CF.settle(repo, cfg, log, target), data)
    callers = _callers(called_from)
    if not force:
        loss = CF.measure(repo, cfg, state, target, callers=callers)
        row = loss.row()
        row["hint"] = hint(loss, target.label) or (
            f"`ddflow cleanup --item {target.label} --apply` deletes it once the item is "
            f"finished, the ignored file(s) above included; {CF.command(target.label)} moves "
            "the whole tree into the salvage folder instead"
            if loss.lines()
            else f"git shows nothing in it beyond its base: `ddflow cleanup --item "
            f"{target.label} --apply` once the item is finished, or the same with --force"
        )
        data["trees"] = [row]
        return O.ok(KIND, **data)
    got = CF.force(repo, cfg, log, state, target, approval=approval, agent=agent, callers=callers)
    return _answer(got, data)


def _answer(got: CF.Forced, data: dict[str, Any]) -> O.Outcome:
    data["trees"] = [got.row]
    if got.removed:
        data["performed"] = [got.why]
        return O.ok(KIND, **data)
    if got.outcome == CF.REFUSED:
        return O.refused(KIND, got.why, **data)
    return O.failed(KIND, got.why, **data)
