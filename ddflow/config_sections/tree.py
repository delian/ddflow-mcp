"""The `[tree]` section: defaults of `ddflow tree` (DX-tree-command).

Re-exported from `ddflow.config`, which assembles `Config` from every section."""

from __future__ import annotations

from dataclasses import dataclass

from ._docs import declare, int_at_least, int_between, knob


@declare("tree")
@dataclass
class TreeConfig:
    """The dependency tree of phases, tasks and bugs (`ddflow tree`, alias `deps`)."""

    depth: int = knob(
        3,
        doc="How many levels of needs `ddflow tree --item ID` walks up or down (default 3); a row at the cut says how many more lie below it and the flag that raises it. Change it for the project (`ddflow config tree.depth 5`), for this machine (add --local), per run (DDFLOW_TREE_DEPTH, or `--depth N`), or over MCP with `ddflow_configure`.",
        check=int_between(1, 100),
    )
    max_rows: int = knob(
        0,
        doc="Most rows `ddflow tree` prints (default 0 = `[output].max_rows`, itself 0 = no cap): the rest is counted and the last line names the flag that narrows the view (`--phase`, `--item`, `--state`, `--depth`) or raises `--max-rows`. Change it for the project (`ddflow config tree.max_rows 200`), for this machine (add --local), per run (DDFLOW_TREE_MAX_ROWS, or `--max-rows N`), or over MCP with `ddflow_configure`.",
        check=int_at_least(0),
    )
