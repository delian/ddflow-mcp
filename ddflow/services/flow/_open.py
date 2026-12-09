"""PR flow: opening a request.

Part of the former ``ddflow/services/flow.py``, split into submodules that stay under
30k chars each (rule r-small-files); see the package docstring for the full story.
"""

from __future__ import annotations

import copy
from dataclasses import dataclass, field
from pathlib import Path

from ...config import Config
from ...core import flow as F
from ...core.model import GateRecord, Item, State
from ...infra import forge as FG
from ...infra import worktree as W
from ...infra.log import EventLog
from .. import choices as CH
from .. import completion as CM
from .. import leases as L
from .. import red_proof as RP
from ._core import _state, stacked_on, target
from ._sync import _remote_tip
from .pr_template import render_body


@dataclass
class Opened:
    item: str
    ok: bool = False
    refused: bool = False
    unavailable: bool = False
    reason: str = ""
    number: int = 0
    url: str = ""
    base: str = ""
    head: str = ""
    stacked_on: str = ""
    created: bool = False
    warnings: list[str] = field(default_factory=list)


def pre_merge_blockers(
    st: State, cfg: Config, item_id: str, *, repo: Path, model: str
) -> list[str]:
    """What would stop this item completing ONCE MERGED. Asked before a request opens.

    A request is where a person's time goes. Opening one for work whose own pipeline is
    unfinished spends that time on something ddflow would then refuse to complete -- and
    the refusal arrives after the merge, when it can no longer stop anything. So the
    verdict is computed as if the merge gate had passed, and anything left is a reason
    not to ask anyone yet. A branch not merged yet is no such reason: the request is what
    merges it. Likewise a fix task's still-open bug: it closes with the task once the fix
    has landed (`--regression-test`, checked then), and the request is what lands it.
    """
    hypo = copy.deepcopy(st)
    it = hypo.items[item_id]
    it.gates["merge"] = GateRecord(gate="merge", outcome="passed")
    blockers = CM.verdict(hypo, cfg, item_id, repo=repo, model=model).blockers
    return [
        b
        for b in blockers
        if CM.UNMERGED_BLOCKER not in b and not b.startswith(CM.OPEN_BUG_BLOCKER)
    ]


def pr_body(
    st: State, it: Item, *, on: Item | None, cfg: Config | None = None, repo: Path | None = None
) -> str:
    """The request body: the layered `[flow].pr_body_template` (`flow/pr_template.py`)."""
    if cfg is None:  # the layered project config, not the bare defaults
        cfg = Config.load(repo) if repo is not None else Config()
    return render_body(st, it, on=on, cfg=cfg, repo=repo)


def open_request(
    repo: Path,
    cfg: Config,
    log: EventLog,
    item_id: str,
    *,
    title: str = "",
    model: str = "",
) -> Opened:
    st = _state(log)
    it = st.items[item_id]
    out = Opened(item=item_id, head=it.branch)
    bad = F.problems(cfg)
    if bad:
        out.refused, out.reason = True, "; ".join(bad)
        return out
    blockers = pre_merge_blockers(st, cfg, item_id, repo=repo, model=model)
    if blockers:
        out.refused = True
        out.reason = (
            f"not opening a request for {item_id}: it could not complete even once "
            f"merged, so a reviewer's time would be spent on something ddflow would then "
            f"refuse:\n" + "\n".join(f"  - {b}" for b in blockers)
        )
        return out
    try:
        forge = FG.detect(repo, cfg)
    except FG.ForgeUnavailable as exc:
        out.unavailable, out.reason = True, str(exc)
        return out
    on = stacked_on(st, it)
    out.base = on.branch if on is not None else target(repo, cfg, it, st)
    out.stacked_on = on.id if on is not None else ""
    path = W.load_path(repo, it.worktree)
    pushed = W.push(path, cfg.flow.remote, it.branch)
    if not pushed.ok:
        out.refused = True
        out.reason = (
            f"push of {it.branch} to {cfg.flow.remote} was rejected: {pushed.err or pushed.out}\n"
            f"If someone committed to the branch on the forge, `git -C {path} pull` and "
            f"merge again. ddflow never force-pushes."
        )
        return out
    try:
        info = forge.find(it.branch)
        if info is not None and info.state == "open":
            if info.base != out.base:
                forge.set_base(info.number, out.base)
                info = forge.view(info.number)
        else:
            info = forge.create(
                head=it.branch,
                base=out.base,
                title=title or f"{it.id}: {it.title}",
                body=pr_body(st, it, on=on, cfg=cfg, repo=repo),
                draft=cfg.flow.pr_draft,
                labels=list(cfg.flow.pr_labels),
                reviewers=list(cfg.flow.pr_reviewers),
            )
            out.created = True
    except FG.ForgeUnavailable as exc:
        out.unavailable, out.reason = True, str(exc)
        return out
    except FG.ForgeError as exc:
        out.refused, out.reason = True, str(exc)
        return out
    data = info.event_data(forge.name)
    data.update(kind=it.kind, author_model=model, review="pending")
    log.append("pr.opened", item_id, data)
    L.release(log, item_id, note=f"in review: {info.url}")
    # The first request is where review policy starts to matter: record whatever was not
    # chosen, so it is followed from here rather than re-decided by the next ddflow.

    CH.adopt_defaults(log, cfg, ["pr_merge", "on_changes_requested", "stack"])
    out.ok, out.number, out.url = True, info.number, info.url
    if cfg.flow.pr_merge == "auto" and on is None:
        _request_auto_merge(repo, cfg, log, forge, item_id, info, out)
    return out


def _request_auto_merge(
    repo: Path,
    cfg: Config,
    log: EventLog,
    forge: FG.Forge,
    item_id: str,
    info: FG.PRInfo,
    out: Opened,
) -> None:
    """`[flow].pr_merge = "auto"`: ask the forge to merge once it may. On a red base under
    hold or promiscuous it is not asked."""
    held, _ = RP.forge_merge_hold(
        repo,
        cfg,
        _state(log),
        item_id,
        base=out.base,
        head_sha=info.head_sha,
        tip=lambda: _remote_tip(repo, cfg, out.base),
        queued=lambda: forge.base_queued(out.base),
        deferred=True,
    )
    if held:
        out.warnings.append(f"auto-merge not requested: {held}")
        return
    try:
        forge.merge(
            info.number,
            strategy=cfg.worktree.merge_strategy,
            head_sha=info.head_sha,
            auto=True,
        )
    except (FG.ForgeError, FG.ForgeUnavailable) as exc:
        out.warnings.append(
            f"auto-merge could not be requested ({exc}); `pr sync` will still "
            f"complete the item once a person merges it."
        )
