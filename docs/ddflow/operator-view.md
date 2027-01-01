# What waits on the operator

`ddflow digest` (MCP `ddflow_view action=digest`) is the one view of everything that waits on a
person: pending approvals and questions, DECIDE tasks, proposed decisions, gate spot-checks,
red main and stalled leases, each with its age, the command that answers it and the chat route.

By default it lists only what the operator must answer; `--all` adds what a lead can do alone, such as
closing a finished phase. It starts with one line, `3 waiting for you (oldest 14d 4h: decide:SB-decide)`,
which `ddflow status` shows too. `--json` and the MCP action give the same facts as data.

`--queue` prints the queue alone: it is quicker, and exits 2 when nothing waits. Without it the digest goes
on with three more parts, and exits 0:

- **progress**: tasks, bugs and phases done of all, then each phase with work in flight or finished lately,
  as a bar, the counts and an estimate; when nothing in it can be taken, why.
- **next**: what the scheduler offers first, and how many items it holds back, by reason.
- **since**: what `ddflow delta` says happened since `--since` (default `[delta].since`): main, lanes
  (with those that stopped unfinished), jobs, completions and merges, new and fixed bugs.

`ddflow digest --away` is the report after an away window instead ([away.md](away.md#when-you-are-back)).

`[digest].watch` names phases to show always, `phases` how many, `next` how many items it
names as next, and `sections` which `ddflow delta` parts.

## The estimate

    estimate 2d 22h to 17d 3h  [chain of 8, 3552 finished items; pace: 42 finished in 7d; ignores rework; ...]

It is a range from two methods, never a promise:

- The low end is the **longest chain** of unfinished work (`ddflow metrics forecast --phase ID`), as if
  there were an agent for everything.
- The high end is the **pace**: the work left, at the speed work was finished over `[digest].eta_window`
  (7 days). The phase's own speed is used when it finished at least `[metrics].min_samples` items in that
  time, else an equal share of the project's among the phases that moved. The high end is never below the
  chain's own cautious end.
- A link of the chain that waits for another item's files now adds the usual wait for files.

The work left is the phase's own and whatever its longest chain waits for in other phases. `low confidence`
means that the two methods differ by more than `[digest].eta_disagree` times, or that only one of them could
be used; the line says which. `+ your answers (...)` names the queue entries that work on the way waits for:
the estimate holds only once they are answered. With too little finished work, or a dependency cycle, the
estimate is `unavailable` and says why; it is never shown as zero.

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

No port. The collectors are pure (State, Config, `now`), and so are `services/digest/render.py` (the words),
`progress.py` (the phases) and `eta.py` (the estimate); `api/reporting/digest.py` reads the clock port and
passes `now`. `api/reporting/digest_full.py` puts the parts below the queue together from these and from
the section builders of `ddflow delta`: no figure is measured twice.
