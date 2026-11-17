"""The `[intake]` section: the phase-add intake freeze (D-scope-focus-2026-11).

Creating a new PHASE is refused (in `enforce` mode) while open tasks are at or above
`freeze_at`; the freeze ships in `warn` mode and enforces only once the operator turns it
to `enforce` (r-safe-by-default). Bugs and the Now list are excepted because neither is a
new phase: they are filed through `bug found` and `task add`, which the freeze never
checks. Re-exported from `ddflow.config`."""

from __future__ import annotations

from dataclasses import dataclass

from ._docs import declare, int_at_least, knob

#: The modes `[intake].freeze` takes.
FREEZE_MODES = ("warn", "enforce", "off")


@declare("intake")
@dataclass
class IntakeConfig:
    """The intake freeze: no new phases while open tasks are at or above a threshold."""

    freeze: str = knob(
        "warn",
        doc="What `phase add` does while `freeze_at` or more tasks are open (D-scope-focus-2026-11): 'warn' adds the phase and names the count and how to end the freeze, so the operator sees the intake is over the threshold without a day-one refusal; 'enforce' refuses the phase, naming the next step (finish enough open work to fall under `freeze_at`, or raise it); 'off' leaves the check off. Ships in 'warn' (r-safe-by-{default} names the default in the decision; the operator confirms enforce). Bugs and the Now list are not phases, so `bug found` and `task add` are never frozen. An organisation can lock it in its shared config.",
        choices=FREEZE_MODES,
        strictest=(
            "enforce",
            "a phase is refused while open tasks are at or above the threshold",
        ),
    )
    freeze_at: int = knob(
        1500,
        doc="The number of open tasks at or above which `phase add` is refused (or warned, per `freeze`): no new phases until fewer than this are open, each phase still taking a named user, a falsifier and a kill date (D-scope-focus-2026-11). Bugs and the Now list are excepted as `freeze` says. Default 1500. An organisation can override and lock the threshold for every clone; 0 is refused as invalid -- `freeze = 'off'` is how the check is turned off, not a silent threshold.",
        check=int_at_least(1),
    )
