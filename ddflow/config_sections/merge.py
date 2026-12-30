"""The `[merge]` section: what `ddflow merge` does when required gates are not settled.

Re-exported from `ddflow.config`, which assembles `Config` from every section."""

from __future__ import annotations

from dataclasses import dataclass

from ._docs import declare, int_at_least, knob


@declare("merge")
@dataclass
class MergeConfig:
    """Landing a branch (`ddflow merge`)."""

    require_gates: str = knob(
        "warn",
        doc="What `ddflow merge` does when the item still has required gates without a settled outcome (silent, unavailable, partial, failed review). 'warn' (default, D-scope-focus-2026-11): the branch lands, the result and a progress line list the exact unmet gates and the board reads 'merged, awaiting gates'; `complete` is where they bind. 'refuse': the merge is refused and names the unmet gates; a person passes `--force`, an agent passes `--force --approval ID` (an operator approval bound to that exact command, single-use, not spent by a refused call) and the landing is recorded as a `merge.forced` event naming the gates it overrode. Under `[flow].integration = pr` the same check runs before the request opens (Bc6c07dfe52): `refuse` refuses opening it and `warn` opens it naming the unmet gates. A failed review and a failed check (`[gates].merge_blocked_by_failed`) refuse in both modes; `unrun_checks` decides about a check with no result. An agent's edit of this knob is a `config.set`, which needs a person's approval.",
        choices=("warn", "refuse"),
        strictest=("refuse", "a merge with unsettled required gates needs --force and an approval"),
    )
    unrun_checks: str = knob(
        "refuse",
        doc="What `ddflow merge` does when a check the item's pipeline includes (`[gates].merge_blocked_by_failed`: ci, unit_tests) has no result: it is recorded unavailable, or never ran (D-merge-refuses-unrun-checks). 'refuse' (default): the merge is refused before any git action, naming each check and the `ddflow gate run` for it; a person passes `--force`, an agent `--force --approval ID`, and the landing is recorded as `merge.forced`. 'warn': it lands and the warning names the checks. Not counted: a pipeline without the check (a documents-only item), a partial that ddflow accepted as baseline-red or that awaits the scheduled whole-suite run, a check the merge queue ran itself. A FAILED check refuses in both. Strictest first: refuse, warn. An agent's edit of this knob is a `config.set`, which needs a person's approval.",
        choices=("refuse", "warn"),
        strictest=("refuse", "a merge of an item whose checks gave no result is refused"),
    )
    stale_gate_evidence: str = knob(
        "refuse",
        doc="What `ddflow merge` does when a gate in `fresh_gates` holds a passed or partial outcome recorded at a commit other than the branch head being merged, with files the item itself changed since (Bd6e420f545: a baseline-red partial ci from before later commits let lint-failing code reach main). 'refuse' (default): the merge is refused before any git action, naming the gates and the exact `gate run` to repeat; a difference only in files the item never touched (the base moved) does not count, and evidence naming no readable commit is unknown, never a refusal. 'off': not checked. Strictest first: refuse, off. An agent's edit of this knob is a `config.set`, which needs a person's approval.",
        choices=("refuse", "off"),
        strictest=("refuse", "a merge over a gate outcome recorded at an older head is refused"),
    )
    fresh_gates: list[str] = knob(
        factory=lambda: ["ci", "unit_tests", "@reviewers"],
        doc="Gate ids whose passed or partial outcome must describe the branch head `ddflow merge` lands (see `stale_gate_evidence`). A command gate (ci, unit_tests) is judged by the commit it ran at. `@reviewers` stands for every reviewer gate the project defines: rubber_duck, critic, standards and any gate of its own that declares a `reviewer` (B46c07428d2), so a project's own review gate is checked without being listed. A review (B978b46ac45: a merge landed two reviews passed on an older tree) is judged by its own rule, the one `complete` prints as 'passed on a different tree': the files the round reviewed or the item changes differ, a wording-only edit (`[review].doc_globs`), a test answering a finding (`[review].triage_ignore_globs`) and a review kept under `[locks].review_reuse` aside; a `[lease].shared_globs` file that only a merge of the base changed since the round does not count either. The refusal names the gate and `ddflow review <id> --gate <gate>`. A gate recorded skipped or unavailable claims nothing about a tree and is not checked here (`require_gates` weighs it). Name the review gates one by one instead of `@reviewers` to check only those; remove a gate from the list to stop checking it.",
    )
    pending_asks: str = knob(
        "refuse",
        doc="What `ddflow merge` does while a request to a person that names the item is still unanswered: an approval request or an open question (`ddflow approvals pending`; B978b46ac45: an item parked on a pending approval was landed). 'refuse' (default): the merge is refused before any git action and names each request with the next calls: `ddflow wait --approval <id>` once the person has answered, or `ddflow approvals withdraw <id>` by the agent that filed it when the question no longer matters. A pin re-record request (`ddflow pins regenerate --approval request`) names a pin, not an item: it holds the merges of the agent that filed it, and the merge-queue landing of an item that agent released (Bfc85d019fe). A request about another item, an answered one and an expired one do not count. Under `[flow].integration = pr` the same check runs before the request opens. 'off': not checked. Strictest first: refuse, off. An agent's edit of this knob is a `config.set`, which needs a person's approval.",
        choices=("refuse", "off"),
        strictest=(
            "refuse",
            "a merge of an item with an unanswered request to a person is refused",
        ),
    )
    stale_pins: str = knob(
        "warn",
        doc="What `ddflow merge` does when the tree it lands carries a stale pin file (golden snapshot, transcript, generated knob table; `ddflow pins regenerate --check`; Bb24dd5d331: the merge driver fires only on a textual conflict, so a merge that adds a knob without re-recording a pin leaves it red on main). 'warn' (default): the branch lands and the post-merge progress line names the stale pins (`[pins].merge_check`). 'refuse' (independent of merge_check): the merge is refused before any git action, names the pins and the command (`ddflow pins regenerate`, which an agent files for approval), unless the pin is already stale on main and listed by the live `pins refresh-main` owner of that very target commit (event-log commits aside), with its recipe unchanged by the branch (the exemption goes by recipe: drift the branch adds to such a pin is not detected). The check is read-only, with the merged tree's own config, each recipe bounded by `[pins].after_merge_timeout_s`; under 'refuse' a check that cannot finish, or a merged tree that cannot be made, refuses the merge as unverified. Strictest first: refuse, warn. An agent's edit of this knob is a `config.set`, which needs a person's approval.",
        choices=("warn", "refuse"),
        strictest=("refuse", "a merge whose tree carries a stale pin is refused naming it"),
    )
    unapproved_pins: str = knob(
        "refuse",
        doc="What `ddflow merge` does when the branch changed a BEHAVIOURAL pin file (`[pins].behavioural`, or a recipe in neither list) to content no approval or person's run of `ddflow pins regenerate` put on record: the pin's test run with DDFLOW_UPDATE_GOLDEN=1 or `pytest --snapshot-update`, or an edit by hand. Pin files are left out of review staleness, so that approval is the only check on them. 'refuse' (default): the merge, and the completion of an item whose branch was landed by hand, are refused naming the files and the command (`ddflow pins regenerate --only NAME --approval request`), which also covers content already in the tree. 'warn': it lands and says so. What the branch got from its base (a sync, a clean merge or rebase of an approved change) is not counted. The pins and recipes are the target's, joined with the branch's. Strictest first: refuse, warn. An agent's edit of this knob is a `config.set`, which needs a person's approval.",
        choices=("warn", "refuse"),
        strictest=("refuse", "a behavioural pin nobody approved does not land"),
    )
    tree_guards: str = knob(
        "warn",
        doc="What `ddflow merge` does with the whole-tree checks (`[ci].tree_guards`, `[ci].tree_guards_command`) on the tree that would land, the branch merged with its target as it is now. They run before any git action, unless the item's ci already passed them on that same tree; a failure the target shows too, with the same text, is named and does not count. The outcome is recorded on the item as `tree_guards`. 'warn' (default): the branch lands and the progress lines name what failed. 'refuse': a check that failed, or that could not run, refuses the merge with the next command. 'off': they do not run. A merge queue landing is covered by the queue's own ci run while the target stands where that run found it. A merge that only opens a pull request runs none.",
        choices=("off", "warn", "refuse"),
        strictest=("refuse", "a merge whose tree fails a whole-tree check is refused naming it"),
    )
    fix_known_red: str = knob(
        "tolerate",
        doc="What the standalone run of `[merge].when_main_red = promiscuous` does with another known red, one already red on the target with the same failure text, that a bug-fix item's change reaches (Bb5f5792407: a fix for a red ratchet could not land while another red covered the file it edits, so reds blocked each other). 'tolerate' (default): for an item that fixes a bug the failing set after the change must be a subset of the known reds: the tests it declares as targets (its own test files and the test files its `globs` name) must pass, a failure that is not a known red with the same text holds, and a known red outside those targets is named and does not hold. 'hold': every known red the change reaches holds, as for any other item. Strictest first: hold, tolerate. An agent's edit of this knob is a `config.set`, which needs a person's approval.",
        choices=("hold", "tolerate"),
        strictest=("hold", "a known red a fix reaches holds it, declared target or not"),
    )
    red_reconfirm_tries: int = knob(
        1,
        doc="How many times `ddflow merge` re-runs a failed post-merge check on the commit it failed at before that failure keeps a merge out (MR-red-confirm-before-enforce; Bb5f5792407 catch-22). Counted per failing commit from the recorded re-runs (`ci.result` of scope reconfirm), never by the clock: at most this many re-runs that reach a verdict (exactly one with the default, even when merges race: each claims its attempt atomically under the events lock) and, apart from them, at most this many that could not happen. The re-run is the same check on exactly that commit, detached from the moved target; if it passes the red is not reproduced, ends, and the merge goes on with the pass recorded; if it fails the red is confirmed and blocks as before; a run that could not happen counts as a try and clears nothing. Only a red resting on a failed local post-merge check is re-run (not a whole-suite record, not a remote workflow). 0 turns re-running off. At least 0. Setting it to 0 is the strict side; an agent's edit of this knob is a `config.set`, which needs a person's approval.",
        check=int_at_least(0),
    )
    when_main_red: str = knob(
        "promiscuous",
        doc="What `ddflow merge` does while its target branch is RED (DX-main-red-state; `ddflow main` says why): a NEW failing test in the newest whole-suite record of that branch, or a failed post-merge check that no closed bug has answered. The target is [worktree].base_ref, the repository default branch or the item's release or environment branch, not necessarily a branch named main. 'promiscuous' (default): the merge lands only when the change's own tests pass standalone, on the source commit merged with the target in a clean detached worktree: the test files it adds or modifies, the tests the selector finds for each changed code file (`[gates]` selection bounds, no file budget) and the always-run guards, run with `[gate.unit_tests].command` (pytest) and its timeout. Where the covering tests cannot be narrowed (a hub module, test infrastructure) the whole suite runs too and only already red failures not covering the change are tolerated. A failing test, a code file no test covers, a timeout, a partial result or a run that could not happen holds the merge. Documents only (`[gates].doc_globs`) with no covering test lands, recorded as nothing to run (even where an always-run guard is declared). 'hold': every merge that does not fix the red is refused before any git action; the fix task of the red's bug and the item that broke the branch still merge. 'warn': the branch lands and a progress line names the red. 'allow': the branch lands with no warning; progress still records the red and the policy. Known-red ids never make a branch red. Strictest first: hold, promiscuous, warn, allow. Loosening it needs the operator or an approval they answered; tightening is free. Change it for the project (`ddflow config merge.when_main_red hold`), for this machine (add --local), per run (DDFLOW_MERGE_WHEN_MAIN_RED), or over MCP with `ddflow_configure`.",
        choices=("hold", "warn", "allow", "promiscuous"),
        strictest=("hold", "a merge that does not fix a red working branch is refused"),
    )
