# What waits on the operator

`ddflow digest` (MCP `ddflow_view action=digest`) is the one view of everything that waits on a
person: pending approvals and questions, DECIDE tasks, proposed decisions, gate spot-checks,
red main and stalled leases, each with its age, the command that answers it and the chat route.

Two kinds were added for the operator's "what do I owe" question (SC-operator-view):

| kind | lists | why line |
|---|---|---|
| `approval_unspent` | an approval a person gave that nobody spent, with its lane and the seconds left (`[approvals].use_ttl_s` after the answer) | `lapses in <n>s` |
| `paused_owes` | an unleased paused item whose handoff note owes a pending approval (see pause-note.md) | the pause note and the owed ids |

Both are derived on every read; nothing is stored. Entries leave when the fact stops being true
(the approval is spent or lapses, the item is claimed again or the approval answered). No knob,
no new tool or action: the rows live in `services/digest/sources.py` and the collectors in
`services/digest/collect_waits.py`.

## Ports and adapters

No port. The collectors are pure (State, Config, `now`); `api/reporting/digest.py` passes `now`.
