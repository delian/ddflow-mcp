"""The renderers of `ddflow tree` (DX-tree-command): pure functions of a `core.depstree.Tree`.

Text is an indented tree, one row per line; JSON a stable dict; Mermaid a ``graph TD`` of the
rows (an edge reads NEEDER --> NEEDED, whichever way the tree was walked).
"""

from __future__ import annotations

import re
from typing import Any

from ..core.depstree import Row, Tree

INDENT = "  "
_UNSAFE = re.compile(r"[^A-Za-z0-9_]")


def _mark(row: Row) -> str:
    if row.mark.startswith("+"):
        return f"  ({row.mark[1:]} more below: raise --depth)"
    return f"  ({row.mark})" if row.mark else ""


def _line(row: Row) -> str:
    label = f"bug {row.status}" if row.kind == "bug" else row.status
    text = f"{INDENT * row.depth}{row.id}  [{label}]"
    if row.title:
        text += f" {row.title}"
    if row.note:
        text += f"  {row.note}"
    if row.waiting_on and row.kind not in ("phase", "bug") and row.status == "blocked":
        text += f"  waits for {', '.join(row.waiting_on)}"
    return text + _mark(row)


def text(tree: Tree) -> str:
    if not tree.rows:
        return "nothing to show: no item matches"
    lines = [_line(r) for r in tree.rows]
    if tree.hint:
        lines.append(f"... {tree.hint}")
    return "\n".join(lines)


def as_json(tree: Tree) -> dict[str, Any]:
    return {
        "view": tree.view,
        "root": tree.root,
        "rows": [
            {
                "id": r.id,
                "kind": r.kind,
                "title": r.title,
                "state": r.state,
                "status": r.status,
                "depth": r.depth,
                "waiting_on": list(r.waiting_on),
                "mark": r.mark,
                "note": r.note,
            }
            for r in tree.rows
        ],
        "truncated": tree.truncated,
        "hint": tree.hint,
        "total": tree.total,
    }


def _node(iid: str) -> str:
    return _UNSAFE.sub("_", iid)


def _edges(tree: Tree, r: Row, nid: str) -> list[str]:
    """The edges a row adds: a bug to its fix task; in an item view its parent row (needer to
    needed, whichever way it was walked); in a phase view the needs it still waits for."""
    if r.kind == "bug" and r.parent:
        return [f"  {nid} --> {_node(r.parent)}"]
    if tree.view in ("item", "critical") and r.parent:
        a, b = (nid, _node(r.parent)) if tree.direction == "down" else (_node(r.parent), nid)
        return [f"  {a} --> {b}"]
    return [f"  {nid} --> {_node(n)}" for n in r.waiting_on]


def mermaid(tree: Tree) -> str:
    out = ["graph TD"]
    seen: set[str] = set()
    edges: list[str] = []
    for r in tree.rows:
        nid = _node(r.id)
        if nid not in seen:
            seen.add(nid)
            label = f"{r.id} {r.title}".strip().replace('"', "'")[:60]
            out.append(f'  {nid}["{label} [{r.status}]"]')
        for edge in _edges(tree, r, nid):
            if edge not in edges:
                edges.append(edge)
    return "\n".join(out + edges)
