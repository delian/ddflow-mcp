"""The `sync` command, declared once: merge an item's recorded base into its branch."""

from __future__ import annotations

from ..registry import Command, Param, by_tool
from ..tools._common import _api


def _call(repo, a, agent, called_from=None):
    return _api().lifecycle.sync(
        repo,
        item=a.get("item") or "",
        check=bool(a.get("check")),
        keep_local=bool(a.get("keep_local")),
        agent=agent,
        called_from=called_from,
    )


COMMANDS: tuple[Command, ...] = (
    Command(
        path=("sync",),
        summary="merge the item's recorded base into its branch when that is safe; --check only measures",
        tool="ddflow_sync",
        tier="standard",
        help_group="Doing the work",
        description=(
            "Merge the item's recorded base branch into its worktree branch (never rebase) when safe: "
            "refuses with uncommitted changes, aborts on a conflict and names the files, reports how many "
            "merged commits touch the item's globs and which recorded gates stay valid. check=true measures only."
        ),
        wire_shape=(["sync", "NOPE", "--check"], {"item": "NOPE", "check": True}),
        wants_called_from=True,
        call=_call,
        payload=(
            "item",
            "base",
            "status",
            "behind",
            "touching_globs",
            "pin_files",
            "conflicts",
            "dirty",
            "detail",
            "aborted",
            "kept_copy",
            "kept_files",
            "merged_files",
            "left_over",
            "gates_valid",
            "gates_stale",
            "gates_unverified",
            "gates_not_passing",
            "text",
        ),
        render=lambda out, a: out.data.get("text") or out.reason,
        params=(
            Param(
                "item",
                help="The item (default: the item whose worktree this is).",
                positional=True,
                nargs="?",
            ),
            Param("check", type="boolean", help="Only measure the drift; merge nothing."),
            Param(
                "keep_local",
                type="boolean",
                help="Merge although the tree has uncommitted work: it is moved into a "
                "folder of `[worktree].salvage_dir`, the merge runs, and the work is put back. What "
                "does not merge with the base stays there, and the answer names it.",
            ),
        ),
    ),
)

BY_TOOL = by_tool(COMMANDS)
