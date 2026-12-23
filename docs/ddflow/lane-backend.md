# Lane backends

One interface for how a controller runs a lane (CP-backend-iface): `start`, `steer`, `report`, `stop`,
`status`, `logs` (`ddflow/services/lanes/backend.py`). A backend is a registry entry in `BACKENDS`; the in-process
`spawn` engine (`spawn --run`) is the first (`ddflow/api/lane_backend.py`). `http-session` (`lane-backend-http.md`: steer, stop with child abort, status, report and logs over a
session HTTP API), `tmux` (`lane-backend-tmux.md`: a lane in a tmux pane with steer by typed line, report by pane capture, start through the spawn gate), `codex-exec` (`codex-lane.md`: the `spawn` backend restricted to codex templates and lanes), paseo, orca and cloud-agent backends register the same way. This is the level above the `Lane` transport contract
(`adapters.lanes`), which drives one agent process.

A backend overrides only the verbs it has. Any other verb answers `unavailable` (exit 2, `unavailable`
in the data), never imitated: a cloud agent without steer says so. `spawn` cannot steer a running lane.

## Start gate

A start goes through the engine's refusals: the kill file, `spawn.enabled`, a template a person approved
at its digest (a bot cannot create or edit one), `spawn.max_children`, `spawn.max_depth`, and the per-caller
start cap `spawn.max_starts` (0 = none; counts the caller's lanes still in the registry). The claim of the
lane carries the starting caller's identity.

## Foreign ids

Handles a backend is given are recorded with `api.lane_foreign_id` as `(backend, kind)`: `paseo/agent-id`,
`tmux/target`, `orca/terminal`, `<harness>/session-id`. The supervisor records the agent's session id
itself, once, when the stream reports it (`api.lane_backend.record_session`); a refused value is skipped.

## Ports and adapters

No new external port: the interface is a pure service module (`services/lanes/backend.py`, over the
existing `adapters.registry.Registry` and `core.outcome`), and the `spawn` backend
(`api/lane_backend.py`) only calls the API functions that already reach the filesystem and processes
through their ports. `logs` is there for daemons (DM-supervisors share this one interface); `spawn` has
none. A fake backend for other tests is `BackendBase` with the verbs a test needs overridden.
