# The lane exit report

`ddflow stop` writes one `lane.exit_reported` event: per item the lane held, its decision
(`completed`, `paused`, `parked`, `left`, `lost`, `kept`), the one-line reason, what a paused
item still owes (approval ids first, then gates; see pause-note.md) and the lane's last step.

`ddflow lanes` shows it under a stopped lane: `exit report: paused T1 (why; owed: ...); last step X`
and the state `stopped (exit reported)`. A lane that could not write one (an agent killed by the
user or the app, an idle timeout) gets a DERIVED line from the ledger: `exit report (derived):
last step <gate or step>, last event <kind>, class <lane.ended class or unknown>; owed: ...`. An
older log has neither and renders as before. The listing is capped by `lease.pause_listed_files`.

No knob and no new MCP tool: the event is data-declared (templates/events/lane.toml), the view
is derived (services/lanes/exit_report.py, pure).

## Ports and adapters

No port. The writer is `api/lifecycle/leaving.py` (the imperative shell, event log); the reader
is pure and gets `now` from the lanes ledger.
