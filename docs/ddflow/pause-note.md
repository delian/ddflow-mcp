# The pause note (handoff)

A pause (`ddflow pause`, and every pause `ddflow stop` makes) writes one `item.paused` event
with the stopper's words and the item's state at that moment:

| field | meaning |
|---|---|
| `note` | why the agent stopped (required for `pause`; `stop` builds it from the gate state) |
| `next` | the next step (`ddflow pause --next`; default: resume with `ddflow claim <id>` then the first owed gate) |
| `owed` | pending approval ids first (a person's), then every unsettled gate of the pipeline |

`ddflow show <id>` (and its JSON `handoff`), the brief's "Paused: resume here" block and the
MCP `show` print `paused by <agent> at <time>: <reason>; next: <step>; owed: <gates> (+N more)`,
fenced as agent data. The listing is capped by `lease.pause_listed_files`; the JSON is whole.

The views are folds of the log: a log written before `next` and `owed` renders without them.
Works with any agent and stack; no knob is added. MCP: the same `pause` action of
`ddflow_lease`, parameter `next`.

## Ports and adapters

No new port. `services/pause_note.py` is pure (state in, text out): it reads the folded
state (the event-log port), the gate pipeline (`services.gates`) and the asks (`services.ask`);
the clock is the existing `adapters.clock` read once by `api/lifecycle/leaving.py` (the
imperative shell that writes the event). Rendering is in `surfaces/commands/reporting.py`
(CLI) and `api/reporting/records.py` (the wire form MCP returns), so both read the same line.
The tests drive the CLI against a real temporary repository, as the neighbouring stop-protocol
tests do.

## Not in this change

`release`, `abandon`, `discard`, `cleanup --item` and `lane stop` still write their own
events; carrying the same note on them, and a bundle path, is the follow-up task
SC-handoff-note-verbs.
