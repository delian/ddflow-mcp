"""The `[lease]` section: its dataclass, the values it accepts and its knob docs.

Re-exported from `ddflow.config`, which assembles `Config` from every section."""

from __future__ import annotations

from dataclasses import dataclass

from ._docs import declare, int_at_least, knob

#: The one wake-kind enumeration for inbox runtime, CLI and MCP. Display order puts the
#: ordinary free-text kind first; wake urgency is independent (`services.inbox.wake_reason`).
REASONS = ("message", "ready", "merge_offer", "yield")

#: Wake kinds only ddflow itself sends: no surface offers them to an agent's own message.
EVENT_REASONS = ("approval",)


@declare("lease")
@dataclass
class LeaseConfig:
    """Crash-recoverable ownership of a work item."""

    claim_needs_author: bool = knob(
        True,
        doc="Whether a claim is refused when the claiming agent's author model is unknown (operator decision on REV-unknown-author-fail-closed): with no declared model and no `[agent].family`, review cannot tell the author's own model from an independent reviewer. The refusal says how to declare one: `ddflow session start --model <id>` (a bare family name such as `claude` is enough), or `[agent].family` / DDFLOW_AGENT_FAMILY. Never refused: a lane the launcher reserved or launched (it declares the lane's model itself), a session whose `[controllers].role` is `user` or `worker`, a re-claim of a lease already held, and `--force`. Off asks nothing of anyone.",
        check=lambda v: "" if isinstance(v, bool) else "must be true or false",
    )
    ttl_s: int = knob(
        1800,
        doc="Seconds a lease stays valid without a heartbeat. After this it is EXPIRED and reclaimable. Longer = fewer false expiries when an agent is deep in a slow gate; shorter = faster recovery after a crash.",
    )
    heartbeat_s: int = knob(
        300,
        doc="How often a live agent renews its lease. Must be comfortably below ttl_s (a 6x margin is the default) or a slow turn looks like a crash.",
    )
    renew_long_commands: bool = knob(
        True,
        doc="A long command (`gate run`, `review`, `ci run`, `pins regenerate`, and `merge` at its entry and just before the landing) renews the caller's own lease every heartbeat_s while it runs, on the thread running it, so a 20-minute run does not lapse a 30-minute lease. The renewal is liveness only: it is lease bookkeeping and never counts as progress, so an idle holder still reads as idle to progress-based breaking (D-lease-hold-limit). Off: nothing renews during a command and the agent heartbeats itself. On, no heartbeat loop is needed: a `ddflow heartbeat` for a finished or released item succeeds and renews nothing, and `ddflow doctor` lists the heartbeat processes whose item is finished.",
    )
    renew_log_min_s: int = knob(
        120,
        doc="A heartbeat is written to the log only when the lease's last written renewal is at least this many seconds old; closer ones are acknowledged and not recorded, so a busy agent's hooks do not fill the log (lease renewals were 43% of a real log's events). A claim, a re-claim and any renewal that changes the worktree, branch, globs or resources are always written. Cost: another clone sees this lease's expiry up to this much earlier than the holder's last heartbeat implies, so the window in force is never wider than heartbeat_s or grace_s (the slack the lease already allows): raising this alone changes nothing. 0 writes every heartbeat.",
        check=int_at_least(0),
    )
    renew_log_local_s: int = knob(
        600,
        doc="The window `renew_log_min_s` uses when the heartbeat can ALSO be kept in this clone's uncommitted liveness file (`.ddflow/local/lease-live`): a heartbeat is written to the log only when the lease's last written renewal is at least this many seconds old (never more than a third of ttl_s, nor half of `[locks].snapshot_max_age_s` while the lease snapshot is on: only lease events refresh that snapshot), so one lane writes about one `lease.renewed` per window instead of one per `renew_log_min_s`. Every reader in this clone (`lanes`, expiry, takeover, claims) reads the lease as renewed at the newest heartbeat, from that file; a reader without it (another clone of the shards) sees the last written renewal, at most this window behind, and ttl_s is at least three windows. A file that cannot be written makes the heartbeat write its event as before. 0 uses `renew_log_min_s` alone (the pre-throttle window); `renew_log_min_s = 0` writes every heartbeat whatever this says.",
        check=int_at_least(0),
    )
    grace_s: int = knob(
        120,
        doc="Extra slack added to ttl_s before an expired lease is reported as reclaimable, absorbing clock skew between machines sharing an NFS checkout.",
    )
    acquire_timeout_s: int = knob(
        30,
        doc="How long to block on the flock arbitrating lease acquisition before giving up. On NFS a contended acquire measured ~135 ms, so 30 s is ~200x headroom.",
    )
    fold_retries: int = knob(
        3,
        doc="A write that decides from a read of the log (a heartbeat, a claim, an update) folds the log OUTSIDE the append lock, then takes the lock only to check that nothing was appended meanwhile. When something was, it lets go and folds again outside the lock, up to this many times; the last try folds inside the lock, so the write is always judged on the log it lands on. On a big log a fold takes seconds, and folding inside the lock stalled every other writer (a 197 MB log: holds of 4-13 s, lock busy 80% of the time). 0 folds inside the lock whenever the log moved (the old behaviour).",
        check=int_at_least(0),
    )
    record_lock_wait_s: int = knob(
        180,
        doc="How long the record step of a FINISHED gate outcome (a measured run, a review, a merge, a person clearing a human gate) keeps trying to acquire the events append lock when it is contended. The outcome is work already done: losing it to a transient timeout -- a lane heartbeat holding the lock under load, in `record_measured` after a command ran to completion (B0b0b67d5e7) -- wastes the whole run. Each attempt waits the time left in this budget (not `acquire_timeout_s`), so the TOTAL wait across attempts never exceeds it; a record that still cannot get the lock gives up once the budget is spent and reports 'could not run' rather than wedging forever. 0 appends once with `acquire_timeout_s`, as before.",
        check=int_at_least(0),
    )
    #: How long a waiter keeps its place in line once it could claim (see the knob doc).
    waiter_reservation_s: int = knob(
        300,
        doc="Claims on a contended file are served first come, first served. A live `ddflow wait` (or a claim refused for an overlap and retried) is a place in line; while a waiter is next and its item could be claimed now, a younger or unqueued claim of an overlapping file is refused as 'reserved for <agent>'. The place lapses this many seconds after the waiter could claim (it woke and did not come back), and at once when its process died or its wait deadline passed, so a dead or slow waiter never blocks anyone for long. 0 turns the queue off: whoever claims first wins.",
    )
    wait_max_s: int = knob(
        600,
        doc="A claim or `update --globs` refused for files another lease holds returns at once and leaves a waiting record (who, which files, since when) instead of making the agent poll while it holds its old files. A waiter that has waited longer than this many seconds while OTHER agents wait for files in its own lease is told which of its own globs to release (`update --globs` without them) or to report a cycle; nothing is taken from it. 0 never tells it.",
    )
    wait_queue: bool = knob(
        False,
        doc="Keep every refused request in a first-in-first-out line per file: a later request for files an earlier waiter asked for is refused as 'queued behind <item>' until that waiter has them or its wait ends. `claim --queue` and `update --queue` ask for it per request. Off: a refusal is only recorded, and whoever asks first when the files free up wins.",
    )
    idle_max_s: int = knob(
        900,
        doc="A lease that another agent waits for (a recorded wait, or a claim of an overlapping file) and that has shown no PROGRESS for this many seconds is marked yield-requested in the holder's heartbeat and in brief. Progress is a commit, a gate outcome, a note or any other event on the item, or a changed file in its worktree; a heartbeat is not progress, because an idle loop renews a lease forever. 0 never asks. Nothing is taken from the holder.",
        check=int_at_least(0),
    )
    hold_max_s: int = knob(
        3600,
        doc="A CONTENDED lease with no progress for this many seconds (see idle_max_s) is BREAKABLE (D-lease-hold-limit): the waiter's claim goes through, recorded as a lease.expired event naming who broke it, why and how long it had been idle, and both agents are told. The holder's branch, worktree and recorded gates are kept for it to be restored (DX-park-and-resume). An uncontended lease is never broken, however old; a lease that shows progress never is. 0 = never (the old behaviour).",
        check=int_at_least(0),
    )
    release_at_merge: bool = knob(
        True,
        doc="The lease ends when `ddflow merge` has landed the branch and recorded it (also when the merge queue's integrator lands it), not when the item completes: 33.5% of all lease-hours fell after the merge, held while completion waited on approvals or an absent agent, and no one else could change the files. `merge` disposes of the tree as before, `complete` needs no lease, a waiter is woken ready, and a merge that fails keeps the lease. Off: the lease is held to `complete`, as before.",
    )
    pause_commit_message: str = knob(
        "wip {item}",
        doc="The message of the commit `ddflow pause` and `ddflow stop` make on the item's branch; `{item}` is the item id. The pause note stays out of it on purpose: the log redacts a note, a commit message would carry it verbatim.",
    )
    stop_lands: str = knob(
        "never",
        doc="What `ddflow stop` may land on the way out (B1af15cdf54: a plain stop merged and completed an item its lane had parked on pending approvals, with two reviewer gates stale). 'never' (default, operator 2026-12-17): stop only pauses what the agent holds and each row names what the item owes; landing is always an explicit `ddflow merge` and `ddflow complete`. 'clean': stop also merges and completes an item when `complete --check` has no blocker and no warning for it (every gate passed on the tree that lands), no approval or question about it waits for a person, and the stop carries no `--note`; it says so on a progress line before it lands, and everything else is paused. `ddflow stop --auto` lands nothing under either. Strictest first: never, clean. Change it for the project (`ddflow config lease.stop_lands clean`), for this machine (add --local), per run (DDFLOW_LEASE_STOP_LANDS), or over MCP with `ddflow_configure`.",
        choices=("never", "clean"),
        strictest=("never", "stop only pauses: it lands nothing"),
    )
    pause_brief_items: int = knob(
        5,
        doc="How many paused items `ddflow brief` lists, the focused item first and then the most recently paused; the rest are counted. 0 lists none. The block also never takes more than half of `[session].brief_max_tokens`.",
        check=int_at_least(0),
    )
    pause_listed_files: int = knob(
        50,
        doc="How many paths the answer of `ddflow pause` names under `committed` and `uncommitted`, which keeps a pause of a huge tree a small result; the event records the counts whatever this says.",
        check=int_at_least(0),
    )
    break_on_timeout: bool = knob(
        False,
        doc="A claim that meets a breakable lease breaks it by itself. Off (default): the waiter must say so (`ddflow claim --break`), so breaking another agent's lease is always a deliberate, attributed act. On: any plain claim of a contended, idle lease breaks it.",
    )
    reconcile_tests: str = knob(
        "affected",
        doc="When this item's merge reconciled files another item changed since this one branched (recorded as merge.reconciled), complete is refused until the tests have passed on the reconciled tree: 'affected' runs the tests the reconciled files select, 'full' the whole suite, 'off' turns the reconcile guard off. D-lease-hold-limit-r2, D-gate-economy-r3.",
        choices=("full", "affected", "off"),
        strictest=("full", "run the whole suite, never the narrower affected set"),
    )
    inbox_max_chars: int = knob(
        2000,
        doc="Longest message a lane's inbox (`ddflow session message`) keeps, in characters; the rest is cut and marked. Messages are untrusted text shown to an agent, so the cap is a bound on what a sender can put in front of it.",
        check=int_at_least(1),
    )
    inbox_max_pending: int = knob(
        50,
        doc="Most undelivered messages a lane's inbox holds; a further send is refused rather than dropping an older one.",
        check=int_at_least(1),
    )
    inbox_max_receipts: int = knob(
        1000,
        doc="Max instance-addressed messages and retained receipts per checkout. A full receipt "
        "store refuses new requests until existing records expire.",
        check=int_at_least(1),
    )
    inbox_ttl_s: int = knob(
        86400,
        doc="Seconds an undelivered inbox message stays before it is dropped, so a lane that never reads cannot keep an inbox forever. 0 keeps them until read.",
        check=int_at_least(0),
    )
    inbox_retain_s: int = knob(
        86400,
        doc="Seconds a DELIVERED inbox message is kept after delivery, so an agent can read it again once a piped `ddflow heartbeat` lost it (bug B-inbox-message-gone-after-heartbeat). `ddflow session inbox` shows them; 0 keeps them.",
        check=int_at_least(0),
    )
    wait_cap_s: int = knob(
        1800,
        doc="Longest one `wait` or `watch` call sleeps unless the caller names `--max-s`; a longer ask is cut and the caller is told to resume with the token. Below the client's idle abort, so a bounded wait is never killed silently.",
        check=int_at_least(1),
    )
    #: report | auto
    reclaim_policy: str = knob(
        "report",
        doc="'report' (default) never steals an expired lease — it names the worktree so a human can rescue in-flight work. 'auto' reclaims it. 'report' exists because a killed agent leaves FINISHED, uncommitted work behind more often than it leaves garbage.",
        choices=("report", "auto"),
        strictest=("report", "never steals a lease, so a crashed agent's work survives"),
    )
    resume_own: bool = knob(
        True,
        doc="The agent whose lease LAPSED resumes it with a plain `ddflow claim` (no --force), with its full glob set, when no live lease overlaps those files; files taken meanwhile are named and refuse the claim. Another agent's lapsed lease is still `recover`'s. Off: the holder needs --force too, as before.",
    )
    #: Paths many items may hold at once (D-shared-globs).
    shared_globs: list[str] = knob(
        factory=list,
        doc='Files EVERY item edits that ddflow must not merge for you -- generated files (a regenerated config, a lockfile): ["configs/default.toml"]. A path inside one of these is exempt from lease-overlap checks (claim, update, next, wait) and counts as covered for any agent holding a live lease at commit time. ddflow does NOT write a merge driver for them: union-merging a generated file interleaves it. Regenerate it after merging, or declare a driver yourself in .gitattributes; doctor notes a shared glob that has none. For append-only files (a changelog) use append_only_globs instead.',
    )
    new_file_globs: list[str] = knob(
        factory=lambda: ["ddflow/templates/upgrade/unreleased/*.toml", "tests/test_*.py"],
        doc="Files each item ADDS as a new file named after its own work -- an upgrade-manifest fragment (`unreleased/knob_added.<section>.<knob>.toml`), one per knob, or the NEW regression test file a fix task adds as `tests/test_*.py` (an edit to an existing test file still needs its glob in the claim). A NEW file matching one of these needs no glob of its own beyond holding some live lease (the commit hook covers it; claim globs are unaffected, so a lease you do take stays exclusive), so two tasks adding different knobs never collide on the directory. An EDIT, rename or delete of an existing file still needs a lease that covers it: another agent's fragment stays theirs. Set [] to require the directory in the task globs again.",
    )
    append_only_globs: list[str] = knob(
        factory=list,
        doc='Files every item APPENDS to -- a changelog, a research log: ["docs/CHANGELOG.md"]. Shared like shared_globs (no lease-overlap check; covered for any live lease holder), and ddflow WRITES "<glob> merge=union" to .gitattributes for each one, so two items\' added lines both survive the merge. Written when this is set through `ddflow config --set/--append-toml` (or ddflow_configure), and re-synced by `ddflow init`/`adopt` after a hand edit; .gitattributes is tracked, so commit it with the config. Only globs in the COMMITTED config get a line: one set with --local is this machine\'s and writes no rule for every clone. doctor reports a missing line.',
    )
    scan_view_trees_max: int = knob(
        16,
        doc="The most worktrees a read-only view (`status`, `brief`) measures for the recovery report. Each measured tree is a `git status` process, so a log with 126 stale leases made `status` spawn hundreds; the trees are ranked by their unmerged-commit signal first, and a tree beyond the cap is still treated as holding work by `recover` and `status` (never as clean) while the brief counts it quietly -- `ddflow recover` always measures every one. 0 measures none in a view.",
        check=int_at_least(0),
    )
    scan_view_verdicts_max: int = knob(
        0,
        doc="The most merged-but-unfinished items for which a read-only view (`status`, `brief`) weighs the full completion (what `complete` would still want), which costs dozens of git calls each. Past the cap the advice says the item is merged and to run `ddflow complete` or `ddflow recover` for the rest. `ddflow recover` always weighs every one.",
        check=int_at_least(0),
    )
