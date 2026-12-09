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
