"""The `checkpoint` command, declared once: commit the event shards mid-task (B189)."""

from __future__ import annotations

from ..registry import Command, Param, by_tool
from ..tools._common import _api


def _call(repo, a, agent):
    return _api().lifecycle.checkpoint(repo, push=bool(a.get("push")), agent=agent)


COMMANDS: tuple[Command, ...] = (
    Command(
        path=("checkpoint",),
        summary="commit the event shards alone, mid-task, so a clone or pull sees the log",
        tool="ddflow_checkpoint",
        family="ddflow_admin",
        action="checkpoint",
        tier="standard",
        help_group="Doing the work",
        description=(
            "Commit .ddflow/events (and the blobs they name) and nothing else, without finishing an "
            "item. push=true also pushes, only when the operator turned on [log] checkpoint_push "
            "(never to the default branch without checkpoint_push_main); otherwise it says it did not."
        ),
        wire_shape=(["checkpoint"], {}),
        call=_call,
        payload=("committed", "note", "pushed", "text"),
        render=lambda out, a: out.data.get("text") or out.reason,
        params=(
            Param(
                "push",
                type="boolean",
                help="Also push the commit, if the operator allowed it ([log] checkpoint_push).",
            ),
        ),
    ),
)

BY_TOOL = by_tool(COMMANDS)
