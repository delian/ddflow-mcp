# Parking: a lane that loses its lease keeps its work (DX-park-record)

A lease that ends with a worktree behind it used to leave only a `lease.expired` or
`lease.released`: nothing said why the lane stopped or when to take it up again. Now every such end
also records `lane.parked`. This restarts the abandoned DX-park-and-resume on main's lease code and
folds in the findings of its reviews.

## The record

`lane.parked` (item, holder, branch, worktree, the gates passed, the commits and uncommitted paths
at that moment, the reason, the cause and the RESTORE CONDITION) is written under the log's lock in
the same step as the lease end, so a lease never ends without its park (`expire`'s `then` hook).
Causes: `break` (an idle lease broken for a waiter: restores when that waiter's item merges),
`expiry` (restores when its files are free), `forced` (a forced release) and `person`
(`ddflow lanes park`). A lease with no worktree attached, or an item already finished, parks nothing.
`lane.resumed` is written by the claim that takes the item back (the parked lane's own identity needs
no override); `lane.discarded` by `lanes discard`.

Restore conditions: `operator` (a person resumes it), `free` (nothing blocks it), `item:ID` (that item
merged, finished or was removed), `glob:G` (no live lease holds files overlapping G; empty means the
item's own globs) and `time:ISO` (the time passed). Whether a park may be restored NOW is derived
(`services/parking.standing`), never stored: parked, resume-ready, reclaimed (someone holds the item)
or moot (it finished).

## Read and act

- `ddflow lanes parked` (MCP `ddflow_lanes view=parked`): open parks, resume-ready first, then oldest
  first; one older than `[lanes] park_report_s` is flagged OVERDUE.
- `ddflow lanes resume <item>` on a parked item: the derived brief (unfinished gates in order, the work
  attached from the live tree, its last notes, the exact next commands; every recorded text is fenced
  as data). It starts nothing: launching a lane from the worktree is the dispatcher's
  (DX-dispatch-supervise).
- `ddflow lanes park <item> [--restore KIND[:TARGET]] [--reason WHY]` ends the lease and parks;
  `lanes discard <item> --reason WHY` gives the work up (a reason is required). Over MCP the restore
  and the reason go in `text`: `restore=item:T3 why`. No new tool and no new parameter: three values of
  the existing `lanes` view and a text convention.

## Configure it

`[lanes] park` (default true; false records nothing), `[lanes] auto_resume` (`advise` lists a ready
park first, `off` only lists it) and `[lanes] park_report_s` (86400; 0 never flags). Four ways: the
config file, `ddflow config lanes.park false`, the MCP view above, and a prompt such as "park T7 until
T3 merges". `ddflow help parking`.
