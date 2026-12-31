# What waits on the operator

`ddflow digest` (MCP `ddflow_view action=digest`) is the one view of everything that waits on a
person: pending approvals and questions, DECIDE tasks, proposed decisions, gate spot-checks,
red main and stalled leases, each with its age, the command that answers it and the chat route.

By default it lists only what the operator must answer; `--all` adds what a lead can do alone, such as
closing a finished phase. It starts with one line, `3 waiting for you (oldest 14d 4h: decide:SB-decide)`,
which `ddflow status` shows too. Exit 0 when something is listed, 2 when nothing is. `--json` and the MCP
action give the same entries as data.

`ddflow digest --ask ID` prints the exact question to put to the operator in a chat dialog: what it is
about, why it is theirs, since when, and as choices the recommended default, another decision in their own
words, or not now. A waiting approval or question is asked in its own words instead, because its answer is
checked against them (`ddflow approvals attest`). For any other entry the lead records the answer with the
command it prints; the dialog itself is no proof, so where proof is needed file the question first with
`ddflow approvals question`. It writes nothing.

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

No port. The collectors are pure (State, Config, `now`); `services/digest/render.py`
(the words) is pure too; `api/reporting/digest.py` reads the clock port and passes `now`.
