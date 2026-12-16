"""`cleanup --force`: remove a worktree `--apply` leaves alone, after saving what it holds
(CLN-force-any-worktree).

The order is fixed, and each step can stop the removal:

1. **measure** (`loss.assess`): a tree a live lease holds, an adopted one, one a live process
   works in, one the caller stands in and one with a worktree nested inside are refused,
   whoever asks and whatever is passed;
2. **authorise** (OPERATOR Q71df8d9fc1): an agent forces by itself when the item is done,
   abandoned or removed; a tree of an open item (or of none) that holds work is the gated verb
   `cleanup.force`, an operator approval bound to the tree as it was measured. A person's own
   `--force` needs none;
3. **save** (`salvage.save`): the diff, the files and the commits, under `.ddflow/local/`;
4. **re-measure**: a tree that changed while it was being saved is kept;
5. **remove** through `dispose_tree`, the one guarded removal: the leases are read again
   under the log's lock, and `worktree.removed` is recorded.
"""

from __future__ import annotations

import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ...config import Config
from ...core import clock as CK
from ...infra import fsio
from ...infra import worktree as W
from ...infra.container import default_worktree_root
from ...infra.log import EventLog
from .. import approval as AP
from .. import sessions as S
from ..approvals import consume as CN
from ..approvals.canon import Canon
from ..leaseclock import localize
from . import loss as LS
from . import salvage as SV
from .model import _key
from .plan import _claimed_by, our_trees
from .stranded import _protected

VERB = "cleanup.force"
SOURCE = "cleanup-force"
REMOVED, REFUSED, FAILED, NOTHING = "removed", "refused", "failed", "nothing"


@dataclass(frozen=True)
class Target:
    """One worktree to look at: where it is, its branch, and the item that claims it."""

    #: None: the item is known and has no worktree left.
    tree: Path | None
    branch: str = ""
    item: Any = None

    @property
    def label(self) -> str:
        """What `--item` takes for it: the item's id, or the tree's name when no item claims it."""
        return self.item.id if self.item is not None else (self.tree.name if self.tree else "")


@dataclass
class Forced:
    """What one forced removal did. ``row`` is the tree's wire row, with ``saved`` filled in."""

    outcome: str
    why: str = ""
    row: dict[str, Any] = field(default_factory=dict)

    @property
    def removed(self) -> bool:
        return self.outcome == REMOVED


def command(label: str, *, approval: bool = False) -> str:
    """The exact next call for the tree ``label`` names."""
    return f"`ddflow cleanup --item {label} --force" + (" --approval request`" if approval else "`")


def _base(root: Path, cfg: Config, item: Any) -> str:
    return (
        (item.base if item is not None else "") or cfg.worktree.base_ref or W.default_branch(root)
    )


def target_of(repo: Path, cfg: Config, state: Any, label: str) -> Target | None:
    """The tree ``label`` names: an item's recorded tree (or the tree on its branch), else a
    ddflow tree of that directory name which no item claims. None when it names neither."""
    root = W.repo_root(repo)
    item = state.items.get(label)
    if item is not None:
        if item.worktree:
            return Target(W.load_path(root, item.worktree), item.branch, item)
        # no recorded tree: only a tree in ddflow's own worktree root on the item's branch is
        # its tree. A checkout of that branch anywhere else is someone's, never inferred.
        home = (root / default_worktree_root(cfg.worktree.root)).resolve()
        on_branch = next(
            (
                p
                for p, b in our_trees(root, cfg)
                if item.branch and b == item.branch and home in Path(p).resolve().parents
            ),
            "",
        )
        return Target(Path(on_branch) if on_branch else None, item.branch, item)
    by_branch, by_path = _claimed_by(root, state)
    for path, branch in our_trees(root, cfg):
        if Path(path).name == label and not (by_branch.get(branch) or by_path.get(_key(path))):
            return Target(Path(path), branch, None)
    return None


def measure(
    repo: Path,
    cfg: Config,
    state: Any,
    target: Target,
    *,
    callers: tuple[Path | None, ...] = (),
    table: Any = None,
) -> LS.Loss:
    """`loss.assess` for ``target``, with the leases of ``state`` as its guard."""
    root = W.repo_root(repo)
    item = target.item
    assert target.tree is not None, "a target with no tree has nothing to measure"
    return LS.assess(
        root,
        target.tree,
        base=_base(root, cfg, item),
        branch=target.branch,
        item=item,
        guard=_protected(root, cfg, state),
        callers=callers,
        table=table,
        ours=root / default_worktree_root(cfg.worktree.root),
        own=tuple(cfg.worktree.local_files),
    )


def canon_of(log: Any, loss: LS.Loss) -> Canon:
    """The command an approval is of: this tree, as it was measured."""
    return Canon(
        verb=VERB,
        agent=log.agent_id,
        item=loss.item or loss.name,
        target=loss.path,
        state=loss.digest(),
    )


def refusal(loss: LS.Loss, *, by_agent: bool) -> str:
    """The refusal of a tree only the operator gives up, with the next call."""
    whose = (
        f"item {loss.item} is {loss.item_state or 'open'}, not done or abandoned"
        if loss.item
        else "no item claims it, so nothing says its work is finished with"
    )
    label = loss.item or loss.name
    nxt = (
        f"{command(label, approval=True)} (the operator answers in chat), then the same with "
        "`--approval <id>`"
        if by_agent
        else command(label)
    )
    return (
        f"cannot remove {loss.path}: {whose}, and it would lose: {'; '.join(loss.lines())}. "
        f"That is the operator's to give up: {nxt}."
    )


def authorise(
    log: Any, cfg: Config, loss: LS.Loss, *, approval: str, agent: str
) -> tuple[dict[str, Any] | None, str, str]:
    """(proof, refusal, pending): who allowed this removal, WITHOUT spending an approval.
    ``pending`` is an approval id the caller spends once the tree is gone (as `merge_force`)."""
    if not loss.needs_approval:
        return {"by": "rule", "why": f"item {loss.item or loss.name} is finished with"}, "", ""
    by_agent = bool(AP.agent_marker(agent))
    if not by_agent:
        return {"by": "person"}, "", ""
    if not approval:
        return None, refusal(loss, by_agent=True), ""
    canon = canon_of(log, loss)
    if approval != CN.REQUEST:
        d = CN.check(log, canon, approval, cfg=cfg)
        return (d.stamp, "", approval) if d.ok else (None, d.message, "")
    d = CN.operator_gate(
        log, cfg, canon, approval_id=approval, reason="; ".join(loss.lines()), auto=False
    )
    return (d.stamp, "", "") if d.ok else (None, d.message, "")


def _repair(loss: LS.Loss) -> bool:
    """Point a broken `.git` file back at the registration git still keeps for this tree."""
    try:
        fsio.atomic_write(Path(loss.path) / ".git", f"gitdir: {loss.repair}\n")
    except OSError:
        return False
    return True


def _note(log: EventLog, cfg: Config, loss: LS.Loss, saved: SV.Saved, proof: dict) -> None:
    """The forced removal as a session note, so `ddflow report` lists it. Best effort."""
    try:
        sid = S.resolve(log)[0]
        text, _ = S.redact(
            f"cleanup --force removed worktree {loss.path} "
            f"(item {loss.item or 'none'}, {loss.item_state or 'unclaimed'}; allowed by "
            f"{proof.get('by') or proof.get('ask') or 'approval'}); "
            f"saved: {saved.dir or 'nothing to save'}",
            cfg,
        )
        log.append("session.note", sid, {"text": text, "item": loss.item, "source": SOURCE})
    except (OSError, ValueError, KeyError, RuntimeError):
        # a note that could not be written undoes nothing: the tree is gone and recorded
        return


def _row(loss: LS.Loss, saved: SV.Saved | None = None) -> dict[str, Any]:
    row = loss.row()
    if saved is not None:
        row["saved"], row["ref"] = saved.dir, saved.ref
    return row


def force(
    repo: Path,
    cfg: Config,
    log: EventLog,
    state: Any,
    target: Target,
    *,
    approval: str = "",
    agent: str = "",
    callers: tuple[Path | None, ...] = (),
) -> Forced:
    """Remove ``target``'s tree in the module's five steps; see the module text."""
    root = W.repo_root(repo)
    state = localize(state, log, CK.now_utc().timestamp())
    loss = measure(repo, cfg, state, target, callers=callers)
    if loss.blockers:
        return Forced(
            REFUSED, f"cannot remove {loss.path}: " + "; ".join(loss.blockers), _row(loss)
        )
    proof, why, pending = authorise(log, cfg, loss, approval=approval, agent=agent)
    if proof is None:
        return Forced(REFUSED, why, _row(loss))
    # the approval is of the tree as the operator was shown it: a repair below changes what
    # is measured, never which request the approval answered
    asked = canon_of(log, loss)
    if not loss.readable and loss.repair and _repair(loss):
        loss = measure(repo, cfg, state, target, callers=callers)
        if loss.blockers:  # readable now, and it shows what no one may remove
            return Forced(
                REFUSED, f"cannot remove {loss.path}: " + "; ".join(loss.blockers), _row(loss)
            )
    try:
        saved = SV.save(root, loss)
    except SV.SalvageError as exc:
        return Forced(FAILED, f"nothing was removed: {exc}", _row(loss))
    again = measure(repo, cfg, state, target, callers=callers)
    if again.blockers or again.digest() != loss.digest():
        kept = f" (what was saved so far is in {saved.dir})" if saved.dir else ""
        return Forced(
            FAILED,
            f"nothing was removed: {loss.path} changed while it was being saved{kept}; run again",
            _row(again, saved),
        )
    return _remove(repo, cfg, log, target, loss, saved, proof, (asked, pending))


def _remove(
    repo: Path,
    cfg: Config,
    log: EventLog,
    target: Target,
    loss: LS.Loss,
    saved: SV.Saved,
    proof: dict[str, Any],
    approved: tuple[Canon, str],
) -> Forced:
    """Step 5: the guarded removal of a tree already authorised and saved."""
    root = W.repo_root(repo)
    assert target.tree is not None
    relock = loss.locked is not None and W.git(root, "worktree", "unlock", loss.path).ok
    wt = W.Worktree(
        item=loss.item or loss.name, path=target.tree, branch=target.branch, base=loss.base
    )
    # late-bound: honours monkeypatch of the package attr, as `apply` does
    by_rule = proof.get("by") == "rule" and target.item is not None
    disposed = sys.modules[__package__].dispose_tree(
        repo,
        cfg,
        log,
        wt,
        forced_by=f"{VERB}: saved at {saved.dir or 'nothing to save'}",
        # allowed because the item is finished with: re-read under the lock, so an item
        # reopened while its tree was being saved keeps the tree
        **({"item": target.item, "only_finished": True} if by_rule else {}),
    )
    if disposed.removed and target.tree.exists():
        where = f" (what was saved is in {saved.dir})" if saved.dir else ""
        return Forced(
            FAILED,
            f"{loss.path} is still there: some of it could not be deleted{where}",
            _row(loss, saved),
        )
    if not disposed.removed:
        if relock:  # the lock was someone's statement: put it back on a tree that stays
            W.git(root, "worktree", "lock", "--reason", loss.locked or "", loss.path)
        outcome = REFUSED if disposed.outcome == "refused" else FAILED
        return Forced(outcome, f"kept {loss.path}: {disposed.why}", _row(loss, saved))
    note = ""
    asked, pending = approved
    if pending:
        spent = CN.spend(log, asked, pending, cfg=cfg)
        if not spent.ok:
            note = f" (the approval {pending} could not be recorded as used: {spent.message})"
    _note(log, cfg, loss, saved, proof)
    left = (
        f"; branch {target.branch} is kept: {disposed.branch_left.splitlines()[0][:120]}"
        if disposed.branch_left
        else ""
    )
    where = f"saved {saved.dir}" if saved.dir else "nothing to save"
    return Forced(REMOVED, f"removed worktree {loss.name} ({where}){left}{note}", _row(loss, saved))
