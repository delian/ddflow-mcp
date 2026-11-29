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
        "promiscuous",
        doc="What `ddflow merge` does while a working branch is RED (DX-main-red-state): a NEW failing test in the newest whole-suite record of the resolved target branch, or a failed post-merge check that no closed bug has answered. 'promiscuous' (default): land a merge only when the branch is proven unrelated to red tests/files; overlap or unknown overlap is refused. 'hold': refuse every merge that does not fix the red branch. 'warn': land every such merge with a red-branch warning. 'allow': land every such merge under an explicit operator policy without a red warning, but retain the red and effective policy in merge progress evidence. The target is [worktree].base_ref or the repository default branch, never necessarily a branch literally named main. Known-red ids never make a branch red. An agent's edit of this knob is a person-approved config.set.",
        choices=("hold", "warn", "allow", "promiscuous"),
        strictest=("hold", "a merge that does not fix a red working branch is refused"),
    )
