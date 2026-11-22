"""The `[merge]` section: what `ddflow merge` does when required gates are not settled.

Re-exported from `ddflow.config`, which assembles `Config` from every section."""

from __future__ import annotations

from dataclasses import dataclass

from ._docs import declare, knob


@declare("merge")
@dataclass
class MergeConfig:
    """Landing a branch (`ddflow merge`)."""

    require_gates: str = knob(
        "warn",
        doc="What `ddflow merge` does when the item still has required gates without a settled outcome (silent, unavailable, partial, failed review). 'warn' (default, D-scope-focus-2026-11): the branch lands, the result and a progress line list the exact unmet gates and the board reads 'merged, awaiting gates'; `complete` is where they bind. 'refuse': the merge is refused and names the unmet gates; a person passes `--force`, an agent passes `--force --approval ID` (an operator approval bound to that exact command, single-use, not spent by a refused call) and the landing is recorded as a `merge.forced` event naming the gates it overrode. Under `[flow].integration = pr` the same check runs before the request opens (Bc6c07dfe52): `refuse` refuses opening it and `warn` opens it naming the unmet gates. A failed review or failed ci gate refuses in both modes. An agent's edit of this knob is a `config.set`, which needs a person's approval.",
        choices=("warn", "refuse"),
        strictest=("refuse", "a merge with unsettled required gates needs --force and an approval"),
    )
    when_main_red: str = knob(
        "hold",
        doc="What `ddflow merge` does while main is RED (DX-main-red-state; `ddflow main` says why): a NEW failing test in the newest whole-suite record of main, or a failed post-merge check that no closed bug has answered. 'hold' (default): a merge of an item that does not fix main is refused before any git action, naming the red, its owner and the fix task; the fix task of the red's bug, and the item that broke main, still merge. 'warn': the branch lands and a progress line names the red. Known-red ids (failing in the earlier record too) never make main red. Nobody forces past a hold: the way through is the fix task, or this knob set to 'warn'. An agent's edit of this knob is a `config.set`, which needs a person's approval. Change it for the project (`ddflow config merge.when_main_red warn`), for this machine (add --local), per run (DDFLOW_MERGE_WHEN_MAIN_RED), or over MCP with `ddflow_configure`.",
        choices=("hold", "warn"),
        strictest=("hold", "a merge that does not fix a red main is refused"),
    )
