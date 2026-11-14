"""The `submodules` command: the repository's submodules and the leases that cross them,
declared once for the CLI and the MCP entry (an action of `ddflow_view`, CN-submodule-detect).

Read-only. The claim's own checks are `[submodules].cross_lease` and `.verify_tree`."""

from __future__ import annotations

from ..registry import Command, Param
from ..tools._common import _api


def _text(out, a) -> str:
    return (out.data.get("text") or out.reason or "").rstrip("\n")


COMMANDS: tuple[Command, ...] = (
    Command(
        path=("submodules",),
        summary="git submodules: which exist, which are unusable in a tree, which an item's globs cross",
        description=(
            "The repository's git submodules (`.gitmodules` entries and index gitlinks), which "
            "of them are not initialised or point at the parent repository in the tree (the "
            "item's own worktree with --item, else this one), and with --item the globs of "
            "that item that cross a submodule boundary. Read-only; the claim refuses such a "
            "lease and such a tree by default (`[submodules]` knobs)."
        ),
        tool="ddflow_submodules",
        tier="all",
        wire_shape=(["submodules"], {}),
        call=lambda repo, a, agent: _api().submodules_view(
            repo, item=a.get("item") or "", agent=agent
        ),
        payload=("tree", "submodules", "problems", "crossings", "text"),
        render=_text,
        params=(
            Param(
                "item",
                default="",
                metavar="ID",
                help="Judge this item: its own worktree, and its globs against the submodule paths.",
            ),
        ),
        family="ddflow_view",
        action="submodules",
        help_group="view",
    ),
)
