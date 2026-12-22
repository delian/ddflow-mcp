"""The `[pins]` section: where the pin recipes live and how a regeneration behaves.

Re-exported from `ddflow.config`, which assembles `Config` from every section."""

from __future__ import annotations

from dataclasses import dataclass

from ._docs import declare, int_at_least, knob

#: What `[pins].after_merge` accepts.
PINS_AFTER_MERGE = ("amend", "leave", "off")
#: What `[pins].merge_check` accepts.
PINS_MERGE_CHECK = ("fast", "all", "off")


@declare("pins")
@dataclass
class PinsConfig:
    """Pin files (golden snapshots, transcripts, generated tables) that regenerate themselves."""

    recipes_file: str = knob(
        ".ddflow/pins.toml",
        doc="The project's pin recipes, as data: one `[[pin]]` table per kind of pin file with `name`, `files` (the pin files it owns), `check` (an argv; exit 0 = the pin is current) and `regen` (an argv that re-records it, touching only what differs), and optionally `env` (a table of environment variables given to `regen` only, never to `check`, so a check can not re-record what it is checking). `{python}` in an argv is this interpreter; in ddflow's own checkout it runs that checkout's code (not the installed ddflow's), so a clone verifies its own pins. `ddflow pins regenerate [--check] [--only NAME]` runs them; a new kind of pin is a new table, no code. Relative to the repository root.",
    )
    timeout_s: int = knob(
        900,
        doc="Seconds one recipe's check or regeneration may run before it is stopped and reported as failed.",
        check=int_at_least(1),
    )
    after_merge_timeout_s: int = knob(
        120,
        doc="Seconds one recipe command may run when the post-merge hook runs it. A merge must not wait for a test suite: a recipe that does not finish in this time is reported as UNAVAILABLE (never as failed) and the hook exits cleanly. A recipe table with `after_merge = false` is not run by the hook at all (the golden-snapshot suites are those in this repository); `ddflow pins regenerate` runs every recipe, bounded by `timeout_s`.",
        check=int_at_least(1),
    )
    after_merge: str = knob(
        "amend",
        doc="What the post-merge hook installed by `ddflow pins regenerate --install` does after a merge: 'amend' (regenerate the stale pins and fold them into the merge commit; other dirty files stay as they are, other staged changes stop the fold), 'leave' (regenerate and leave the files changed for you to commit) or 'off' (do nothing).",
        choices=PINS_AFTER_MERGE,
        strictest=(
            "leave",
            "never rewrites a commit; the regenerated files are left for you to commit",
        ),
    )
    parallel: int = knob(
        4,
        doc="How many pin checks `ddflow pins regenerate` runs at once (a check only reads). Re-recording is always one recipe after another: a test suite refuses to run while another recipe changes the working tree. 1 runs every check in turn.",
        check=int_at_least(1),
    )
    progress_s: int = knob(
        30,
        doc="Seconds between the lines `ddflow pins regenerate` prints on stderr while recipes are still running, naming them, so a long regeneration can be told from a hang. 0 prints only a line when a recipe starts and finishes.",
        check=int_at_least(0),
    )
    merge_check: str = knob(
        "fast",
        doc="What `ddflow merge` says about the pin files once a merge has landed. 'fast' (default): it CHECKS the pins the post-merge hook may run (read-only, each bounded by after_merge_timeout_s), reports the stale ones, and NAMES the pins the hook never runs (a recipe with `after_merge = false` runs a test suite) so a stale golden pin is never silent. 'all': it also checks those suite recipes, which makes the merge wait for them (each bounded by after_merge_timeout_s; a check that times out is reported as not finished, never as stale). 'off': it says nothing about pins.",
        choices=PINS_MERGE_CHECK,
        strictest=(
            "fast",
            "checks the pins the hook may run and names the rest, without making a merge wait for a test suite",
        ),
    )
    refresh_main_ttl_s: int = knob(
        7200,
        doc="Seconds the owner of `ddflow pins refresh-main` keeps the refresh of main's stale pins: one lane re-records them (so the same drift is not re-recorded, and approved, by every lane that meets it), another caller is refused naming the owner, and the ci pins precheck reads the record to say a pin is stale on main apart from one this item made stale. A lane that died holding it loses it after this long; the owner coming back (for an approval it waited on) takes it again.",
        check=int_at_least(1),
    )

    evidence_preview: bool = knob(
        True,
        doc="Whether a `pins regenerate` approval request shows the diff the regeneration would write: it is computed in a scratch copy of the tree (the recipes run there, bounded by `timeout_s`) before the request is filed, and only for a NEW request. Off: the request still names the work item and carries the agent's `--why`, and says the diff was not computed.",
    )
    evidence_lines: int = knob(
        12,
        doc="How many changed lines in all a `pins regenerate` approval request quotes (each clipped to `[approvals].reason_chars`); the per-file diffstat is always shown, and the request says how many lines were left out. 0 shows the diffstat only.",
        check=int_at_least(0),
    )

    evidence_files: int = knob(
        20,
        doc="How many changed pin files a `pins regenerate` approval request lists (and at least `[pins].evidence_lines` of them): a pin set of thousands of files must not make an unbounded request. The rest are counted, not listed.",
        check=int_at_least(0),
    )

    derived: list[str] = knob(
        factory=lambda: ["readme-*", "default-toml"],
        doc="Pin recipes (names, `*` globs allowed) whose files are DERIVED: the deterministic output of code (README tables, the knob table, tool tables, default.toml). An agent's `pins regenerate` re-records a stale derived pin WITHOUT an approval, because it can only reflect the code, and proves it with the recipe's own `check`; the run is refused when a generated region was edited by hand, and a recipe that changed text outside its generated region is undone. The recipes file must be the primary checkout's own. A name also in `behavioural`, or in neither list, still asks a person.",
    )
    behavioural: list[str] = knob(
        factory=lambda: [
            "golden-snapshots",
            "setup-ops-transcript",
            "result-schemas",
            "knowledge-pin",
            "loop-transcript",
        ],
        doc="Pin recipes (names, `*` globs allowed) whose files record expected BEHAVIOUR (golden snapshots, transcripts, result schemas): re-recording one can bless a regression, so an agent's `pins regenerate` asks a person (or a policy the operator switched on). A recipe in neither this list nor `derived` is treated the same way.",
    )

    snapshot_max_lines: int = knob(
        20,
        doc="The standing rule `pins_snapshot` (off by default; switch it on in `[approvals].policy` and add `pins.regenerate` to `standing_verbs`) approves an agent's re-record of a BEHAVIOURAL pin only when the diff the regeneration would write changes at most this many lines in all (added plus removed; a binary change counts as over). A larger diff asks a person, with the diff in the request.",
        check=int_at_least(0),
    )
    snapshot_in_globs: bool = knob(
        True,
        doc="Whether the standing rule `pins_snapshot` answers only when every changed pin file lies inside the globs the acting work item claimed (and `snapshot_extra_globs`): a re-record the lane's own change explains. Off: the size and the reason are the only conditions.",
    )
    snapshot_require_reason: bool = knob(
        True,
        doc="Whether the standing rule `pins_snapshot` also needs the agent's own reason (`pins regenerate --why TEXT`).",
    )
    snapshot_extra_globs: list[str] = knob(
        factory=list,
        doc="Pin files, as claim-style globs, the standing rule `pins_snapshot` may answer for besides the acting item's own globs (the pins that follow from every lane's change, e.g. `tests/golden/__snapshots__/**`). Empty by default: only a pin inside the item's own globs.",
    )

    # --- git merge drivers for the files every task touches (LK-baseline-merge-drivers) ---

    baseline_globs: list[str] = knob(
        factory=list,
        doc='Sorted, one-entry-per-line baseline files many tasks edit one line at a time (an allowlist, a ratchet baseline): ["tests/baseline/*.txt"]. `ddflow pins drivers --install` writes "<glob> merge=union" for each, so two tasks\' added lines both survive; `pins drivers` (no flag) shows the lines first, and `pins drivers --check` verifies the merged file is still sorted, unique and free of conflict markers. Pin files and golden indexes are not listed here: they take the regenerating driver from [pins] recipes. Append-only logs are [lease].append_only_globs.',
    )
    mergiraf: bool = knob(
        False,
        doc="Opt-in EVALUATION of Mergiraf (a syntax-aware merge driver) for [pins].mergiraf_globs. Off: nothing about it is read or written. On: `pins drivers` lists the lines and git config it would add and whether the `mergiraf` binary and the minimum git are present; nothing is installed for you, and a missing binary or old git is reported unavailable.",
    )
    mergiraf_globs: list[str] = knob(
        factory=lambda: ["*.py"],
        doc="Files Mergiraf would merge when [pins].mergiraf is on. Mergiraf supports Python.",
    )
    mergiraf_min_git: str = knob(
        "2.44",
        doc="Oldest git (major.minor) for which the recommended Mergiraf setup works (it needs the %P placeholder of git 2.44). An older git is reported unavailable and the driver is not written.",
    )
    mergiraf_keep_pct: int = knob(
        10,
        doc="Mergiraf is kept only if, replayed over past merges, it resolves more than this percent of the textual conflicts (`pins drivers --check` judges numbers you give it); below that the evaluation says drop it.",
        check=int_at_least(0),
    )
