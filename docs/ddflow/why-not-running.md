# Why is this item not running?

`ddflow show <id>` prints one `why` line for every open item nobody is running, and the JSON
carries `why: {kind, line, evidence}` (the evidence is the event ids the line is built from).
It is derived on every read from the folded state and the event list; nothing is stored, so an
old log renders with whatever events it has.

| kind | line says |
|---|---|
| `lapsed` | a lease is recorded but its holder went silent (or its expiry was recorded) |
| `landed` | its branch merged and `ddflow complete <id>` is owed |
| `paused` | the pause note (who, when, reason, next step, owed gates and approvals, see pause-note.md) and whether the lease was released and the tree kept |
| `blocked` | the recorded `item.blocked` reason, or the unmet dependency the plan names |
| `stranded` | a lane's run ended (`lane.ended`, any class but ok) with the item still open, and the move for that class |
| `released` | the last lease was given back, by whom and with which note |
| `ready` | nothing holds it and nothing blocks it |

A running item (live lease), a finished or removed one has no line. `ddflow lanes` uses the same
function for a stopped lane that left no `lane.ended` record whose item an agent paused: its remedy (after the mid-gate case) leads with the line
instead of "last recorded step is ...". No knob and no new MCP tool: the `show` result gains a
field, the listing cap is `lease.pause_listed_files`.

## Ports and adapters

No port. `services/why_not_running.py` is pure (folded state, event list and `now` in, a dict
out); `now` is passed by `api/reporting/records.py` (`adapters.clock`) and by the lanes ledger,
which already receives it. Rendering is in `surfaces/commands/reporting.py`.

## More kinds, and the interrupted list (SC-handoff-note-verbs)

| kind | line says |
|---|---|
| `abandoned` | who gave the item up, when and why (`item.abandoned`) |
| `parked` | a lane lost its lease with work attached: by whom, the cause, the kept tree and branch, and what restores it (`lane.parked`) |
| `discarded` | a person gave parked work up: who and why (`lane.discarded`) |

`ddflow next --state interrupted` prints `why: ...` under each row (JSON: `why` on the row).
Ports and adapters: no port; the same pure derivation, with `now` and the events passed in.
Writer-side `next`, `owed` and `backup` fields on those events are the follow-up SC-handoff-fields.
A bundle or backup path is not a separate field: the kept tree and branch of a parked lane are
the backup, and the line names them. Release and pause notes were already carried (pause-note.md).

## Coverage and the acceptance replay (SC-clarity-eval)

`services/why_not_running.coverage(state, cfg, events, now=)` counts the items nobody is running:
`explained` (they have a reason line), `unknown` with the ids (the line is `unknown: no event`:
an item RUNNING with no lease and no release, expiry or pause event to say why) and the count per
kind. `tests/test_clarity_eval.py` replays a recorded triage run (lanes killed mid-gate, a pause
and release with an owed round behind a pending approval, an approval about to lapse, parked
work discarded, an abandoned item, a lane that wrote its exit report) and asserts: every item
has a reason and none is unknown, every stopped lane shows an exit report and never "reason
unknown", the operator queue lists the owed items, and the change feed names each transition.
