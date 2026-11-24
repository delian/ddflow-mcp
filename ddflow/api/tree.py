"""`ddflow tree`: the dependency tree of phases, tasks and bugs (DX-tree-command).

The state is read through `_load` (the folded log, once); the blocker projection is the
scheduler's own `plan` (what `next` and `status` use); the tree is `core.depstree.build` and the
text, JSON and Mermaid forms are `services.tree_render`. Read-only: no event is written.
"""

from __future__ import annotations

import re
from dataclasses import replace
from pathlib import Path
from typing import Any

from ..core import depstree as DT
from ..core import outcome as O
from ..core.schedule import plan
from ..services import tree_render as TR
from ._base import _load

KIND = "tree"
_WAVE = re.compile(r"^(?:wave:)?(\d+)$")


def options(cfg: Any, args: dict) -> DT.Opts:
    """The `Opts` of a call: the arguments over the `[tree]` and `[output]` defaults."""
    view = str(args.get("view") or "")
    wave = _WAVE.match(str(args.get("wave") or ""))
    rows = int(
        args.get("max_rows") or args.get("limit") or cfg.tree.max_rows or cfg.output.max_rows
    )
    states = tuple(s for s in str(args.get("state") or "").replace(",", " ").split() if s)
    return DT.Opts(
        phase=str(args.get("phase") or ""),
        item=str(args.get("item") or ""),
        up=bool(args.get("up")) or view == "up",
        down=bool(args.get("down")) or view == "down",
        critical=bool(args.get("critical")) or view == "critical",
        depth=int(args.get("depth") or cfg.tree.depth),
        states=states,
        tag=str(args.get("tag") or ""),
        wave=int(wave.group(1)) if wave else None,
        bugs=args.get("bugs") is not False and not args.get("no_bugs"),
        max_rows=rows,
    )


def report(repo: Path, args: dict, agent: str = "") -> O.Outcome:
    """The tree of the call's view. `--mermaid` (or view=mermaid) renders a graph."""
    log, cfg, st = _load(repo, agent)
    opts = options(cfg, args)
    bug = st.bugs.get(opts.item)
    if bug is not None and opts.item not in st.items and bug.fix_task:  # a bug: its fix task
        opts = replace(opts, item=bug.fix_task)
    if opts.item and opts.item not in st.items and opts.item not in st.bugs:
        return O.failed(
            KIND, f"no such item {opts.item!r}: `ddflow tree --phase P` lists a phase", id=opts.item
        )
    me = agent or cfg.agent.id or log.agent_id
    tree = DT.build(st, DT.statuses(plan(st, cfg, agent=me)), opts)
    mermaid = bool(args.get("mermaid")) or str(args.get("view") or "") == "mermaid"
    body = TR.as_json(tree)
    body["text"] = TR.mermaid(tree) if mermaid else TR.text(tree)
    return O.ok(KIND, **body)


def text(out, a) -> str:
    return str(out.data.get("text") or out.reason or "")
