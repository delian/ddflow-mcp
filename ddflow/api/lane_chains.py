"""Lane chains for the surfaces (AD-lane-chain-model): the one function `ddflow next --json` and
`ddflow dispatch --json` call, so the two cannot disagree. The builder is pure
(`core.schedule.chains`); this reads the `[lanes]` knobs and shapes the answer."""

from __future__ import annotations

from typing import Any

from ..core.schedule import chain_scope, chains


def lane_chains(st, cfg, ready) -> dict[str, Any]:
    """The ordered same-lane chains for the ready set and what waits behind it
    (AD-lane-chain-model): `ddflow next --json` `chains` and `ddflow dispatch --json` `chains`.
    The `[lanes]` knobs `chain_max_items`, `chain_max_est_tokens` and `chain_exclude_globs`
    set the cut and `chain_max_rows` how many chains are returned. An item that waits on work
    running in another lane is listed with that dependency under `waits_on`."""
    ids = [i.id for i in ready]
    scope = chain_scope(st, cfg, ids)
    return chains(st, cfg, scope=scope, ready=ids).as_dict(cfg.lanes.chain_max_rows)
