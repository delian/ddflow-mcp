# Item transitions in the since-last-look feed

The "Changed since you last looked" block (the brief and `ddflow changes`) now also names item
state transitions made by other agents, one line per item whatever the number of events:
`started`, `paused`, `paused and released`, `blocked`, `released`, `merged`, `completed`,
`abandoned`, each with its reason from the event: the pause note (with `(approval pending)` when
its owed list names an approval), the block or abandon reason, the release note, the merge sha.
Example, fenced as `kind="item" id="fix-B7744f0e9b3"`: `paused and released by triage-large-b-2:
review round owed (approval pending)`. When the release is by another agent the verb says so:
`paused (released by bob)`.

The newest transition of an item stands (a later start replaces an earlier pause), the order is
the log's Lamport counter, the lines are one fenced plain line each and the block keeps its
budget (`[changes].brief_max_lines`, the existing token cap). The entries are informational
(never pushed by the per-tool hook); old logs render with whatever fields they have. Pure
(`services/changefeed.item_transitions`), no knob, no new tool.

## Ports and adapters

No port: a pure function over the events `services/hookdoors.pending` already reads.
