"""The `[regen]` section: how a conflict or staleness in a regenerable file is classed.

A pin file (golden snapshot, generated table) is derived from sources, so a conflict in it
is not a choice between two sides: it is re-derived from the merged sources, verified, then
committed. This section is the policy, per recipe of `[pins].recipes_file`. It is
configuration only: the readers are the RG-* items (RG-sync-class reads the class,
RG-stale-generated-state the status and the main-red exemption, RG-refresh-trigger the
auto-commit mode and the caps, RG-diff-scope-verify the data-only guard).

Every default is the safe one: a conflict is reported (never resolved for you), staleness is
a warning, main stays red, nothing is committed, and a regeneration may only ADD lines.

Re-exported from `ddflow.config`, which assembles `Config` from every section."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from ._docs import declare, int_at_least, knob

#: What `[regen].conflict_class` and a `recipe_classes` entry accept.
REGEN_CLASSES = ("regenerate", "report", "block")
#: What `[regen].stale_status` accepts.
REGEN_STALE_STATUS = ("off", "warn", "classify")
#: What `[regen].auto_commit` accepts.
REGEN_AUTO_COMMIT = ("off", "propose", "commit")
#: What `[regen].data_only` accepts.
REGEN_DATA_ONLY = ("additions", "any")


def _recipe_classes(value: Any) -> str:
    if not isinstance(value, list):
        return "a list of 'recipe=class' strings"
    for entry in value:
        name, sep, cls = entry.partition("=") if isinstance(entry, str) else ("", "", "")
        if not (name.strip() and sep and cls.strip() in REGEN_CLASSES):
            return f"{entry!r} is not 'recipe=class' with class one of {', '.join(REGEN_CLASSES)}"
    return ""


@declare("regen")
@dataclass
class RegenConfig:
    """Regenerable (pinned) files: what a conflict or a stale copy of one means, and how far
    ddflow may go to re-derive it. Reuses the recipes of `[pins].recipes_file`."""

    conflict_class: str = knob(
        "report",
        doc="What a merge conflict in a file owned by a pin recipe is, when no `recipe_classes` entry names the recipe. 'report' (default): ddflow names the conflicted pin files and resolves nothing. 'regenerate': the conflict is re-derived by the recipe from the merged sources, verified, then committed through the normal merge -- never one side taken as the final answer. 'block': the conflict stops the merge like any other. Read by the sync/merge path (RG-sync-class).",
        choices=REGEN_CLASSES,
        strictest=("report", "names the conflicted pin files and changes none of them"),
    )
    recipe_classes: list[str] = knob(
        factory=list,
        doc='Per-recipe override of `conflict_class`, one \'recipe=class\' string per recipe, the recipe being a `name` in `[pins].recipes_file` and the class regenerate, report or block: ["readme-knobs=regenerate", "golden-snapshots=report"]. A recipe not listed takes `conflict_class`. Set it with `ddflow config --set regen.recipe_classes ...` or, over MCP, `ddflow_configure`.',
        check=_recipe_classes,
    )
    stale_status: str = knob(
        "warn",
        doc="How a pin file that is stale on main is shown. 'off': not derived. 'warn' (default): named in status and the brief as a warning, main stays red. 'classify': named as 'stale-generated' (re-derivable by its recipe) apart from a real failure, so it files no fix item; only `main_red_exempt` also changes what counts as red. Read by RG-stale-generated-state.",
        choices=REGEN_STALE_STATUS,
        strictest=("warn", "a stale pin is a visible warning and never hides a failure"),
    )
    main_red_exempt: bool = knob(
        False,
        doc="Off (default): a stale regenerable file makes main red like any failing check. On: main is not considered red when every failing check is explained by a pin whose recipe is declared, whose regeneration diff passes `data_only` and whose regeneration is approved; the file is re-derived later on the branch merged to. Never on for a failure no recipe explains. Read by RG-stale-generated-state and RG-main-red-classify.",
    )
    auto_commit: str = knob(
        "off",
        doc="What ddflow does with a regeneration it has verified. 'off' (default): nothing is run on its own. 'propose': it re-derives and verifies the files and leaves the change for you to commit. 'commit': it commits them as a normal merge commit with a trailer, within the caps below. An agent still needs the recipe's approval. Read by RG-refresh-trigger.",
        choices=REGEN_AUTO_COMMIT,
        strictest=("off", "nothing is regenerated or committed on its own"),
    )
    data_only: str = knob(
        "additions",
        doc="What a regeneration of a golden snapshot may change (operator 2026-11-16). 'additions' (default): it may ADD lines but never change or remove an existing one; a diff that edits or removes a line is not stale-generated and stays blocking. 'any': any diff the recipe produces within the caps counts (for generated tables whose rows are rewritten wholesale). Read by RG-diff-scope-verify.",
        choices=REGEN_DATA_ONLY,
        strictest=("additions", "a regeneration that edits or removes a line stays blocking"),
    )
    max_regens_per_day: int = knob(
        10,
        doc="Most automatic regenerations of the pin files in one UTC day, across all recipes. Past it ddflow reports and stops: a loop that keeps regenerating is a bug to read, not to repeat. Read by RG-refresh-trigger.",
        check=int_at_least(1),
    )
    max_regens_per_sha: int = knob(
        1,
        doc="Most automatic regenerations for one main commit. A second attempt on the same sha means the first did not converge, and is reported instead. Read by RG-refresh-trigger.",
        check=int_at_least(1),
    )
    max_diff_lines: int = knob(
        2000,
        doc="Most lines (added plus removed) one regeneration may change before it is refused as too large to be a re-derivation. Read by RG-diff-scope-verify.",
        check=int_at_least(1),
    )
