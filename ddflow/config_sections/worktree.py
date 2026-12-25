"""The `[worktree]` section: its dataclass, the values it accepts and its knob docs.

Re-exported from `ddflow.config`, which assembles `Config` from every section."""

from __future__ import annotations

from dataclasses import dataclass

from ._docs import declare, knob


def _behind_ignore_globs_problem(v: object) -> str:
    """`[worktree].behind_ignore_globs`: every entry must be a non-empty string, a path or
    glob `drift.measure` can hand to `inside(path, glob)`. A scalar (`5`) or a non-string
    element (`[1]`) used to load unchecked and crash `drift.measure` later (Be14f715766)."""
    ok = isinstance(v, list) and all(isinstance(g, str) and g for g in v)
    return "" if ok else "a list of non-empty path/glob strings"


#: The longest a bounded wait may be configured (a day): never inf, never unbounded.
MAX_WAIT_S = 86400


@declare("worktree")
@dataclass
class WorktreeConfig:
    """Git worktree isolation for parallel agents."""

    enabled: bool = knob(
        True,
        doc="Whether tasks run in isolated git worktrees. Turn off only for a single-agent, single-task project; parallel agents in one tree destroy each other's work.",
    )
    root: str = knob(
        ".ddflow/worktrees",
        doc="Where worktrees are created, relative to the repo root. Default `.ddflow/worktrees`: inside the project for every agent and harness, so the trees are found, kept and shared in one place (decision D-worktree-home), and git-ignored (`.ddflow/.gitignore`, and a `.gitignore` the root writes into itself), a dot-directory that the default settings of pytest, ruff and ripgrep skip; a tool configured to walk dot-directories or ignore `.gitignore` needs `.ddflow/worktrees` excluded. The former default, `../.ddflow-worktrees`, still works when set; trees created there keep their recorded paths.",
    )
    branch_prefix: str = knob(
        "ddflow/",
        doc="Prefix for auto-created task branches, so `git branch --list 'ddflow/*'` enumerates exactly the machine-managed ones.",
    )
    base_ref: str = knob(
        "",
        doc="Branch new worktrees fork from. Empty means auto-detect the default branch (origin/HEAD, else main, else master) — hardcoding 'main' breaks every 'master' repo.",
        check=lambda v: (
            ""
            if isinstance(v, str) and not v.startswith("-")
            else "must be a branch name; a value starting with '-' is a CLI flag, not a ref"
        ),
    )
    merge_strategy: str = knob(
        "no-ff",
        doc="'no-ff' keeps a merge commit per task (best audit trail), 'ff-only' keeps history linear, 'squash' collapses a task to one commit.",
        choices=("no-ff", "ff-only", "squash"),
        strictest=("no-ff", "keeps every commit and a merge commit; rewrites nothing"),
    )
    remove_on_merge: bool = knob(
        True,
        doc="Remove the worktree after a successful merge. Disable while debugging the pipeline so post-mortem inspection is possible.",
    )
    dispose_finished: bool = knob(
        True,
        doc="Remove a finished item's own worktree and its branch when the item is finished (`complete`, `abandon`, `remove`) and, for a done, abandoned or removed item, at the start of a later `brief` (B79319c6ada, B4757c428f4). Only a clean tree with nothing unmerged is removed, never an adopted tree and never the directory the caller stands in; a tree that holds uncommitted files or unmerged commits is kept and the output says why and how to inspect it. Turn off to keep every tree for post-mortems; `remove_on_merge = false` also keeps them here, since it is the standing 'keep my trees' setting.",
    )
    sweep_min_age_s: int = knob(
        3600,
        doc="How long a done, abandoned or removed item must have been finished before the `brief` sweeps its leftover worktree (`dispose_finished`): the tree of an item finished a moment ago may be the directory an agent is still standing in, so only trees finished longer ago than this are swept at session start.",
        check=lambda v: (
            ""
            if isinstance(v, int) and not isinstance(v, bool) and v >= 0
            else "must be an integer >= 0"
        ),
    )
    removal_wait_s: float = knob(
        600.0,
        doc="How long a claim waits for the removal of the very worktree it would bind (`dispose_tree` removes a tree without holding the event log's append lock, under a per-tree reservation) before it stops with a message to retry. Bounded on purpose; a removal of a large tree can take minutes.",
        check=lambda v: (
            ""
            if isinstance(v, (int, float)) and not isinstance(v, bool) and 0 <= v <= MAX_WAIT_S
            else "must be a number from 0 to 86400 (a bounded wait: never inf or nan)"
        ),
    )
    salvage_dir: str = knob(
        ".ddflow/local/salvage",
        doc="Where `ddflow cleanup --force` moves a worktree that holds work, relative to the repo root (an absolute path is taken as it is). The tree is moved there whole with ONE rename, together with git's own directory for it, so nothing is deleted and nothing has to be listed first; a rename needs the worktrees, the repository and this directory on one filesystem, and a tree that cannot be renamed there stays where it is and the refusal names this knob. The directory ignores itself in git.",
        check=lambda v: "" if isinstance(v, str) and v.strip() else "must be a non-empty path",
    )
    salvage_keep_days: int = knob(
        30,
        doc="How many days a worktree moved into `salvage_dir` is kept. Every `ddflow cleanup` lists the salvage folders with their age, and `ddflow cleanup --apply` removes one older than this, with its `refs/ddflow/salvage/<folder>` ref; the branch of the tree is never touched by this rule. 0 keeps every folder until a person removes it. A folder whose manifest cannot be read has no age and is never removed by the rule.",
        check=lambda v: (
            ""
            if isinstance(v, int) and not isinstance(v, bool) and v >= 0
            else "must be an integer >= 0 (0 = keep forever)"
        ),
    )
    sweep_interval_s: int = knob(
        900,
        doc="The most often the `brief` sweeps finished items' leftover worktrees (`dispose_finished`): the sweep drops a git branch per tree and took 17 s on a project with 96 of them, which no session start should pay on every call. The time of the last sweep is a local stamp (`.ddflow/local/sweep-finished.last`); losing it only brings the next sweep forward. 0 sweeps on every brief, as before.",
        check=lambda v: (
            ""
            if isinstance(v, int) and not isinstance(v, bool) and v >= 0
            else "must be an integer >= 0 (0 = sweep on every brief)"
        ),
    )
    stash_retries: int = knob(
        4,
        doc="How many times a real merge into a tree with uncommitted tracked work is retried when git reports a transient pre-merge failure that merged nothing (`fatal: stash failed`, or an index another process holds -- B-merge-stash-failed-transient). Each retry is the identical command; a merge already begun is never repeated.",
        check=lambda v: (
            ""
            if isinstance(v, int) and not isinstance(v, bool) and v >= 0
            else "must be an integer >= 0"
        ),
    )
    stash_retry_pause_s: float = knob(
        0.25,
        doc="The first pause (seconds) before retrying a transient pre-merge failure that merged nothing (`fatal: stash failed`, or an index another process holds); the nth retry pauses `stash_retry_pause_s * 2**n` (B-merge-stash-failed-transient).",
        check=lambda v: (
            ""
            if isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0
            else "must be a number >= 0"
        ),
    )
    merge_wait_s: float = knob(
        600.0,
        doc="Seconds a merge waits for another ddflow merge or event-log commit in the same checkout. They run one at a time, because a second one in the middle of a merge deletes its state. Past the wait the merge is refused, nothing is merged, and the same command can be run again. 0 tries once.",
        check=lambda v: (
            ""
            if isinstance(v, (int, float)) and not isinstance(v, bool) and 0 <= v < float("inf")
            else "must be a number >= 0"
        ),
    )
    max_parallel: int = knob(
        0,
        doc="Ceiling on simultaneously active task worktrees. Guards disk and CPU; the scheduler queues beyond it rather than refusing. 0 (the default) means FOLLOW the schedule limit -- the adaptive or fixed number of items in flight (`schedule.parallel`) -- and is not unlimited: there is no unlimited setting, the schedule ceiling always bounds it. A nonzero value stays an independent hard cap on worktrees alone. Projects adopted before adaptive parallelism carry an explicit `max_parallel = 4`, which caps auto at 4 worktrees; `ddflow doctor` names it and the remedy `ddflow config --set worktree.max_parallel 0`.",
        check=lambda v: (
            ""
            if isinstance(v, int) and not isinstance(v, bool) and v >= 0
            else "must be an integer >= 0 (0 = follow the schedule limit)"
        ),
    )
    sync_before_start: bool = knob(
        True,
        doc="Merge the base branch into the task branch before work starts. Prevents the 98-commits-behind-and-unmergeable failure that motivated this knob.",
    )
    auto_sync: bool = knob(
        True,
        doc="Bring a lane that is behind its base up to date ONCE, before its ci / unit_tests gates start (and at claim, see `auto_sync_when`), so a failing test is compared with the base the branch actually contains, not a main that has moved on (B1c1e1c9213). A conflict is reported, never resolved; uncommitted work, a merge already in progress and the primary checkout stop it without touching anything; a branch whose ci or unit_tests already passed is left alone (a pass names a commit). Off: nothing is moved, and the baseline is measured at the branch's merge-base with its base. Set with `ddflow config --set worktree.auto_sync false` or `ddflow_configure`.",
    )
    auto_sync_when: str = knob(
        "both",
        doc="When auto-sync runs: 'claim' (a claim that binds an existing tree), 'gate' (before a ci or unit_tests gate starts) or 'both'.",
        choices=("claim", "gate", "both"),
        strictest=("both", "syncs at every moment, so no gate judges a lagging lane"),
    )
    auto_sync_strategy: str = knob(
        "merge",
        doc="How auto-sync brings the base in: 'merge' (default; never rewrites history, leases and recorded gates keep naming real commits) or 'rebase', which REWRITES the branch's unmerged commits and so is used only when you choose it. A rebase that conflicts is aborted and reported.",
        choices=("merge", "rebase"),
        strictest=("merge", "never rewrites a branch's history"),
    )
    auto_sync_refuse_on_conflict: bool = knob(
        True,
        doc="When auto-sync finds a conflict, refuse to start the gate (the conflict is named, the branch left as it was). Off: the conflict is reported and the gate runs on the branch as it is, measured against its merge-base.",
    )
    adopt_existing: bool = knob(
        True,
        doc="When the caller is already inside a linked git worktree, bind the item to THAT tree and branch instead of creating another. Agent harnesses (Claude Code, Cursor) often isolate the agent themselves; without this, claim builds a rival tree and tells the agent to leave the one holding its uncommitted work. Turn off to always create ddflow's own.",
    )
    local_files: list[str] = knob(
        factory=list,
        doc="Git-IGNORED, machine-local files (repo-relative paths) copied from the primary checkout into every worktree a claim binds -- one it creates, the harness tree it adopts, or the item's own tree on a re-claim -- a tool config that must not be committed but is read from each checkout, like .roborev.toml. A copy ddflow made and nobody edited follows a later change to the primary's file (at every claim and before every gate run), so fixing a tool config reaches every live worktree; a file edited in the worktree, or not copied by ddflow, is never overwritten (a kept copy that differs from the primary's is named in the gate's evidence, `local_files_differ`). Never copies a path git tracks (that one arrives with the checkout). A copy that fails is skipped, not raised.",
    )
    behind_ignore_globs: list[str] = knob(
        factory=lambda: [".ddflow/"],
        doc="Paths that do not make a tree 'behind' its base. A tree is behind in CODE when a commit it lacks touches a path outside this list: three quarters of main's commits touch only the event log (`.ddflow/`), so counting them made every worktree behind and every sync, queue re-merge, `max_behind` count and session hint act on a movement that carried no code. The total is still reported beside the code count (`behind by N commit(s) (K touch code)`); a rulebook change under an ignored path still counts as drift (`stale_rules`). Directories end in `/`, other entries are globs; an empty list counts every commit, as before.",
        check=_behind_ignore_globs_problem,
    )
