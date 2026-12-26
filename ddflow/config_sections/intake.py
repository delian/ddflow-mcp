"""The `[intake]` section: the phase-add intake freeze (D-scope-focus-2026-11) and the
request pack, `ddflow plan request` (PRQ-pack-core).

Creating a new PHASE is refused (in `enforce` mode) while open tasks are at or above
`freeze_at`; the freeze ships in `warn` mode and enforces only once the operator turns it
to `enforce` (r-safe-by-default). Bugs and the Now list are excepted because neither is a
new phase: they are filed through `bug found` and `task add`, which the freeze never
checks. Re-exported from `ddflow.config`."""

from __future__ import annotations

from dataclasses import dataclass

from ._docs import declare, float_between, int_at_least, knob

#: The modes `[intake].freeze` takes.
FREEZE_MODES = ("warn", "enforce", "off")
#: The sections of the request pack, in the order it prints them. Structural: each names a
#: builder in `services/intake/sections.py`; which of them run is `[intake].sections`.
PACK_SECTIONS = (
    "done",
    "open",
    "feature",
    "guidance",
    "direction",
    "bugs",
    "code",
    "gaps",
    "placement",
    "milestone",
    "ids",
    "agent_part",
)
#: The sections a `quick` pack keeps: the overlap, what governs, and where it would sit.
QUICK_SECTIONS = ("done", "open", "guidance", "placement", "agent_part")
#: `[intake].depth`: `auto` is `standard` for the command; a caller may ask for `quick`.
PACK_DEPTHS = ("auto", "quick", "standard")


def _sections_check(v) -> str:
    if isinstance(v, list) and v and all(s in PACK_SECTIONS for s in v):
        return ""
    return f"must be a non-empty list drawn from {', '.join(PACK_SECTIONS)}"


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
    request_pack: str = knob(
        "on",
        doc="Whether `ddflow plan request \"<text>\"` answers: 'on' (default) returns the pack, one read that says what exists, what is planned, what governs and where new work would sit for a request that has no item yet; 'off' refuses the command, naming this knob. The pack is a read: it files nothing, leases nothing and is no gate.",
        choices=("on", "off"),
        strictest=("off", "the pack is not served"),
    )
    depth: str = knob(
        "auto",
        doc="How much of the pack `plan request` builds when the caller names no `--depth`: 'quick' keeps the overlap (done, open), the guidance, the placement and the agent's part; 'standard' builds every section of `sections`; 'auto' (default) is standard. A deep pass (external research, architecture, a research note) is the agent's part and is never built by the pack: `deep_at_tasks` says when it is due.",
        choices=PACK_DEPTHS,
        strictest=("quick", "the smallest pack"),
    )
    sections: list[str] = knob(
        factory=lambda: list(PACK_SECTIONS),
        doc="The sections `plan request` returns, in its own fixed order: done, open, feature, guidance, direction, bugs, code, gaps, placement, milestone, ids, agent_part. A project drops the ones it has no use for; `--section` narrows one call.",
        check=_sections_check,
    )
    max_chars: int = knob(
        6000,
        doc="The character budget of the whole pack text. Sections are index-first (id, state, one line, why it matched); when the pack is over the budget the lowest-ranked rows of the longest sections are dropped first and each section says how many it left out. `--max-chars` sets it for one call.",
        check=int_at_least(200),
    )
    section_rows: int = knob(
        5,
        doc="The most rows one section of the pack shows; the rest are counted in its `left out` line. `--rows` sets it for one call.",
        check=int_at_least(1),
    )
    feature_rows: int = knob(
        60,
        doc="The most tasks of the matched phase the pack's feature section lists; the rest are counted in its `left out` line. Tasks that are left come first.",
        check=int_at_least(1),
    )
    feature_share: int = knob(
        8,
        doc="How many lines the feature section keeps for one of another section's when the pack is over its budget: it is the one that says what is left. 1 treats it like the others.",
        check=int_at_least(1),
    )
    landing_items: int = knob(
        200,
        doc="The most finished tasks whose recorded commit the feature section looks up in git, in one batch; the rest read 'not checked' and say why.",
        check=int_at_least(0),
    )
    line_chars: int = knob(
        72,
        doc="The most characters of a record's title a pack row quotes; `ddflow show <id>` has the whole record.",
        check=int_at_least(20),
    )
    why_words: int = knob(
        2,
        doc="How many reasons a pack row names: the rarest words a match shares with the request, and the items a proposed phase was reached through.",
        check=int_at_least(1),
    )
    prefix_chars: int = knob(
        3,
        doc="The length of the free id prefix the pack's ids section proposes from the request's words.",
        check=int_at_least(2),
    )
    relevance_floor: float = knob(
        0.2,
        doc="The text score at or above which a record overlaps a request in `plan request`. Its own floor, deliberately not `[dedupe].show_floor`: a request is a paraphrase of its neighbours, not a duplicate of them, so the duplicate floor answers 'nothing' (B76826fc2be, B6cc80024eb). `--floor` sets it for one call.",
        check=float_between(0.0, 1.0),
    )
    neighbours: int = knob(
        24,
        doc="How many of the best-scoring open items stand for the request where it has no item of its own: their globs feed the guidance and code sections, their tags and phases the placement, and they are the scope of the gaps lint.",
        check=int_at_least(1),
    )
    lint_items: int = knob(
        2000,
        doc="The most items (the neighbours and everything they wait on) the gaps section hands to the plan lint. Above it the lint is reported unavailable with the count, never as 'no findings': the ordering check walks every dependency chain of what it is given.",
        check=int_at_least(1),
    )
    recent_days: int = knob(
        30,
        doc="How long a fixed bug stays in the pack's bugs section after its fix, in days; 0 shows open bugs only.",
        check=int_at_least(0),
    )
    deep_at_tasks: int = knob(
        8,
        doc="The plan size above which the pack tells the agent a deep pass is due (it is also due when the operator says deep, or the plan proposes a new phase); the agent states the expected cost before starting one.",
        check=int_at_least(1),
    )
