"""The canonical state digests of the hook/lease-blocked classes (config.set, pins.regenerate),
as state providers for `ddflow approvals request` (registered with the other providers).

The door at each site computes the same digest when the agent re-runs the command, so an
approval filed by hand and one filed at the door agree byte for byte."""

from __future__ import annotations

import json

from ...core.digest import content_digest

#: The fields the `config.set` approval binds: what is set, to what, in which layer.
CONFIG_SET_FIELDS = ("key", "value", "layer")

#: The argument naming the linked worktree a `config.set` writes its committed file in.
CONFIG_SET_TREE = "tree"


def config_set_state(key: str, value: str, layer: str, tree: str = "") -> str:
    """The digest a `config.set` approval binds: `ddflow config <key> <value> [--local]`.

    ``tree`` is the linked worktree whose committed file is written (as the log stores a
    worktree path), "" for the primary checkout: an approval asked for one checkout is not
    one for another (B542ea15064). The primary's digest carries no tree, so it is the digest
    it always was and an approval answered before this field existed stays spendable.
    """
    record = {k: str(v) for k, v in zip(CONFIG_SET_FIELDS, (key, value, layer), strict=False)}
    if tree:
        record[CONFIG_SET_TREE] = str(tree)
    return content_digest(json.dumps(record, sort_keys=True, separators=(",", ":")))


def config_set_provider(st, item: str, target: str, args: dict[str, str]) -> str:
    """`ddflow approvals request config.set <key> <value>`: it cannot mean the `--local`
    layer (that write is filed at the door), so the layer is always the file layer. A
    request for a linked worktree's file names it (`tree=<path as the log stores it>`)."""
    return config_set_state(item, target, "file", args.get(CONFIG_SET_TREE, ""))


def pins_state(before: dict[str, str | None]) -> str:
    """The digest a `pins.regenerate` approval binds: the pin files as recorded before."""
    flat = {k: (v or "") for k, v in sorted(before.items())}
    return content_digest(json.dumps(flat, sort_keys=True, separators=(",", ":")))
