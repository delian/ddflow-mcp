"""The drift notice: tell an agent its base moved (DX-drift-notice, D-drift-measure).

ddflow cannot push to a running agent, but every agent calls it regularly (heartbeat, brief,
`gate status`) and runs hooks. So the notice is a LINE those surfaces carry, from the one drift
calculation (`drift.measure`): the commits the base gained since the tree forked, split into the
RELEVANT ones (touching the item's globs, the pin files, or the files its own diff changed) and the
rest. `[sync].notify` and `[sync].relevant_commits` decide whether the line is worth saying.

`text_of` and `decide` are pure. ``line`` computes the notice for a tree and says it ONCE per
change of the base's tip per surface (a fingerprint kept in `.ddflow/local/drift-notice.json`): an
agent that heartbeats every five minutes is told once, not every five minutes. It informs and never
refuses, never raises, and writes nothing but that fingerprint.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from pathlib import Path

from ..adapters.fsio import LockTimeout, atomic_write, file_lock
from ..config import Config
from ..core.globs import inside
from . import changes as CH
from . import drift as D
from .enforce.driftchecks import rulebooks
from .pins import pin_files

#: Surfaces that say the notice, each with its own "already told" fingerprint.
SURFACES = ("heartbeat", "brief", "gate_status", "hook")
#: How many of the relevant files the line names before "+N".
NAMED = 3
#: Seconds to wait for the state lock before saying nothing (a notice is optional).
LOCK_WAIT_S = 2.0
_SOFT = (OSError, ValueError, LookupError, TypeError, AttributeError, RuntimeError)


def state_path(repo: Path) -> Path:
    return Path(repo) / ".ddflow" / "local" / "drift-notice.json"


def _load(repo: Path) -> dict[str, str]:
    try:
        d = json.loads(state_path(repo).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return d if isinstance(d, dict) else {}


def _key(surface: str, tree: Path) -> str:
    return f"{surface}:{tree.resolve()}"


def _files(report: D.DriftReport, spec: Iterable[str]) -> list[str]:
    """The paths of the relevant commits that fall under ``spec`` (the item's own files), in
    the order the commits list them, each once."""
    spec = list(spec)
    seen: dict[str, None] = {}
    for c in report.relevant:
        for p in c.paths:
            if any(inside(p, g) for g in spec):
                seen.setdefault(p, None)
    return list(seen)


def _commits_of(report: D.DriftReport, spec: Iterable[str]) -> int:
    """How many of the relevant commits touch a file of ``spec``, what `ddflow sync` counts too."""
    spec = list(spec)
    return sum(any(inside(p, g) for p in c.paths for g in spec) for c in report.relevant)


def text_of(
    report: D.DriftReport, spec: Iterable[str], *, notify: str, relevant_commits: int
) -> str:
    """The notice for ``report`` under the policy, or "" when it is not worth saying."""
    if notify == "off" or not report.behind or not (report.code_behind or report.rules):
        return ""  # nothing behind, or only the event log moved
    rel = len(report.relevant)
    mine = _commits_of(report, spec)
    if notify == "relevant" and not report.rules and rel < max(1, relevant_commits):
        return ""
    n = len(report.commits) or report.behind  # since the last notice, when it was measured so
    base = report.base
    head = f"{base} moved: {n} commit{'s' if n != 1 else ''}"
    if mine:
        names = _files(report, spec)
        shown = ", ".join(names[:NAMED]) + (f" +{len(names) - NAMED}" if len(names) > NAMED else "")
        head += f", {mine} touch{'' if mine != 1 else 'es'} your files" + (
            f" ({shown})" if shown else ""
        )
    elif rel:  # the pin files every item shares: `ddflow sync` settles them itself
        head += f", none of your files; {rel} re-record{'' if rel != 1 else 's'} generated files"
    elif report.code_behind:
        head += f", {report.code_behind} touch code, none of your files"
    if report.rules:
        head += f"; the rules changed there: {', '.join(report.rules)}"
    return f"{head}; run ddflow sync"


def tip_of(tree: Path, base: str) -> str:
    """The sha of the base now ("" when it does not resolve): what 'once per change' compares."""
    return D.stamp(tree, base)


def decide(text: str, tip: str, told: str) -> tuple[str, bool]:
    """``(text to say, whether to remember tip)``: said only when the base's tip is not the one
    already told; a quiet evaluation still remembers the tip, so it is not re-measured."""
    if not tip:
        return text, False
    if tip == told:
        return "", False
    return text, True


def line(
    repo: Path,
    tree: Path,
    surface: str,
    *,
    cfg: Config | None = None,
    item_globs: Iterable[str] = (),
    once: bool = True,
) -> str:
    """The notice for ``tree`` on ``surface``, "" when none is due. Never raises. ``once`` False
    answers every call (a probe or a test); the default says it once per change of the base."""
    try:
        cfg = cfg or Config.load(repo)
        if cfg.sync.notify == "off" or not Path(tree).exists():
            return ""
        base = D.base_of(repo, tree, cfg)
        tip = tip_of(tree, base)
        state = _load(repo) if once else {}
        told = state.get(_key(surface, tree), "")
        if once and tip and tip == told:
            return ""
        changed = CH.changed_paths(tree, base, tip="HEAD", include=("committed",)) or []
        shared = set(pin_files(repo, cfg))  # re-recorded by every item: nobody's own
        report = _measure(repo, tree, base, cfg, item_globs, changed, since=told or None)
        text = text_of(
            report,
            [*item_globs, *(p for p in changed if p not in shared)],
            notify=cfg.sync.notify,
            relevant_commits=cfg.sync.relevant_commits,
        )
        said, remember = decide(text, tip, told) if once else (text, False)
        if remember:
            try:
                _remember(repo, _key(surface, tree), tip)
            except (OSError, LockTimeout):
                return ""  # a notice that cannot be remembered would repeat on every call
        return said
    except _SOFT:
        return ""


def for_tree(repo: Path, here: Path, surface: str, *, cfg: Config | None = None) -> str:
    """`line` for the tree ``here`` (a hook's or a command's working directory): the globs are
    those of the item whose worktree it is. Never raises."""
    try:
        cfg = cfg or Config.load(repo)
        return line(repo, here, surface, cfg=cfg, item_globs=D.item_globs(repo, here, cfg))
    except _SOFT:
        return ""


def _measure(
    repo: Path, tree: Path, base: str, cfg: Config, globs: Iterable[str], diff: list[str], since
) -> D.DriftReport:
    return D.measure(
        repo, tree, base, since=since, cfg=cfg, rulebooks=rulebooks(), globs=list(globs),
        pin_files=pin_files(repo, cfg), diff_paths=diff,
    )  # fmt: skip


def _remember(repo: Path, key: str, tip: str) -> None:
    """Record ``tip`` as told for ``key``. The state file is shared by every hook and command of
    the repository: it is re-read UNDER a lock and only ``key`` is changed, so two processes
    cannot lose each other's entry (a lost entry would tell the same news twice)."""
    p = state_path(repo)
    p.parent.mkdir(parents=True, exist_ok=True)
    with file_lock(p.with_suffix(".lock"), LOCK_WAIT_S):
        state = _load(repo)
        state[key] = tip
        atomic_write(p, json.dumps(state, sort_keys=True), fsync=False)
