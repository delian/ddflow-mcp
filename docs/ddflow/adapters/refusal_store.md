# RefusalStore

The commands of an agent that ddflow refused, kept for the lane's closing report.

## Home

- Port: `ddflow.adapters.refusal_store.RefusalStore`, with its values `Refusal` and `Kept`.
- Default adapter: `ddflow.adapters.refusal_store.LocalRefusals`, a JSON-lines file of the machine,
  `.ddflow/local/refusals.jsonl`. It is git-ignored: the event log is pushed, and a refused command
  line can name a host (operator, 2026-12-29).
- Fake: `ddflow.adapters.fakes.refusal_store.FakeRefusalStore`, in memory.
- Chosen in `ddflow.services.refusals.store`, the one line to change for another place.

## The contract

- `begin()` says that from now on refusals are kept, so that no rows means none. Repeating it changes
  nothing.
- `add(refusal)` keeps one more. Whoever adds it has redacted it.
- `read()` gives `Kept(since, rows, dropped, unread)`, oldest first, or None when nothing was ever kept here.
- `begin` and `add` never raise: a full disk must not change the answer of a command.

The file is bounded (`CAP_BYTES`): the older half goes, `since` moves to the oldest row left and
`dropped` counts what went. A line that a killed writer left torn costs only itself and is counted
in `unread`, as is a row that could not be written (`refusals.missed`, one byte each). So a reader
can always tell "none" from "not known".
