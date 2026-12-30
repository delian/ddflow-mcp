"""The `[away]` section: windows in which agents may do named things without asking (AWY-window).

Re-exported from `ddflow.config`, which assembles `Config` from every section."""

from __future__ import annotations

from dataclasses import dataclass

from ._docs import declare, int_at_least, int_between, knob

#: No setting makes a window longer than this many hours (the operator, Q7bbd6dce2d).
HOURS_CEILING = 72
#: Nor lets one repeat for longer than this many days.
DAYS_CEILING = 366


@declare("away")
@dataclass
class AwayConfig:
    """Away mode: what may happen without a person between a start and an end the operator chose."""

    enabled: bool = knob(
        False,
        doc="Whether an away window can be opened and be in force (default false). It opens nothing by itself: the operator answers `ddflow away open`'s question in the agent's chat, and false also switches off a window that is open. Change it for the project (`ddflow config away.enabled true`), for this machine (add --local) or per run (DDFLOW_AWAY_ENABLED); an agent's edit of any `[away]` setting needs a person's approval.",
    )
    profile: str = knob(
        "conservative",
        choices=("conservative", "standard"),
        strictest=("conservative", "arms the fewer rules"),
        doc="Which rules a window arms when `--profile` is not given: 'conservative' (default) those of `[away].conservative`, 'standard' those of `[away].standard`.",
    )
    conservative: list[str] = knob(
        factory=lambda: ["pins_regenerate", "claim_unavailable"],
        doc="The standing rules (`[approvals].policy` describes each) a 'conservative' window arms (default pins_regenerate and claim_unavailable), whatever `[approvals].policy` and `standing_verbs` say. No other rule than these five can be armed: pins_regenerate, claim_unavailable, review_delta_triaged, accept_baseline_red and complete_unavailable. A setting that names another is refused.",
    )
    standard: list[str] = knob(
        factory=lambda: [
            "pins_regenerate",
            "claim_unavailable",
            "review_delta_triaged",
            "accept_baseline_red",
            "complete_unavailable",
        ],
        doc="The standing rules a 'standard' window arms (default those of 'conservative' with review_delta_triaged, accept_baseline_red and complete_unavailable). The same five are all that can be named.",
    )
    max_uses: int = knob(
        1,
        check=int_at_least(1),
        doc="How often each rule of a window may answer for the same item and target from the operator's answer until the window is over (default 1). The question states it and an open window keeps the number it was opened with. A rule's own limits, such as `[approvals].policy_review_delta_rounds`, apply as well.",
    )
    timezone: str = knob(
        "",
        doc="The operator's time zone as an IANA name such as Europe/Sofia, in which `--from`, `--until` and the days are read and every time is shown (default empty: this machine's zone). A zone that cannot be told is refused, never guessed.",
    )
    start: str = knob(
        "",
        doc="When a window starts if `--from` is not given, as HH:MM (default empty: at once).",
    )
    until: str = knob(
        "",
        doc="When a window ends if neither `--until` nor `--for` is given, as HH:MM (default empty: one of them must be given).",
    )
    days: list[str] = knob(
        factory=list,
        doc="The days a window repeats on if `--days` is not given: mon to sun, or daily (default none: a window opens once); `--days once` asks for a single one all the same.",
    )
    max_hours: int = knob(
        HOURS_CEILING,
        check=int_between(1, HOURS_CEILING),
        doc="The longest a window may be, in hours (default 72, which covers a weekend and is also the limit in the code that no setting passes). Lowering it also ends an open window that is longer.",
    )
    repeat_max_days: int = knob(
        30,
        check=int_between(0, DAYS_CEILING),
        doc="How many days after it was asked for a repeated window may still start (default 30). The question names that last day.",
    )
