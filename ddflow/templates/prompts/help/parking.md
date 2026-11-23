# Parking: a lane that loses its lease keeps its work

When a lease ends with a worktree behind it (broken for a waiter, expired, forced released, or
`lanes park`), ddflow records `lane.parked`: the item, branch, worktree, gates passed, why, and
what would RESTORE it. Nothing is deleted. Whether a park may be restored now, and its resume brief,
are derived from the log and the tree each time.

    ddflow lanes parked                     open parks, RESUME-READY first, OVERDUE flagged
    ddflow lanes resume <item>              a parked item: its derived brief (starts nothing)
    ddflow lanes park <item> [--restore operator|free|item:ID|glob:GLOB|time:ISO] [--reason WHY]
                                            a person ends the lease and parks the work
    ddflow lanes discard <item> --reason WHY    give parked work up (a reason is required)
    ddflow config lanes.park false          record no park (default true)
    ddflow config lanes.auto_resume off     list a ready park without advising its resume (default advise)
    ddflow config lanes.park_report_s 0     never flag an old park (default 86400)

The claim that takes the item back records `lane.resumed`; the parked lane's own identity needs no
override. MCP: `ddflow_lanes view=parked`, `view=park lane=<item> text="restore=item:ID why"`,
`view=discard lane=<item> text="why"`.

Ask your agent, in plain words:

- "Which lanes are parked and which can resume now?"  (it runs `ddflow lanes parked`)
- "Park T7 until T3 merges."  (it runs `ddflow lanes park T7 --restore item:T3`)
- "Throw away the parked work on T9, it was a dead end."  (it runs `ddflow lanes discard T9 --reason ...`)

More: docs/ddflow/parking.md.
