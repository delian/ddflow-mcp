# Lane backends

One interface for how a controller runs a lane (CP-backend-iface): `start`, `steer`, `report`, `stop`,
`status` (`ddflow/services/lanes/backend.py`). A backend is a registry entry in `BACKENDS`; the in-process
`spawn` engine (`spawn --run`) is the first (`ddflow/api/lane_backend.py`). tmux, paseo, orca, opencode-http
and cloud-agent backends register the same way. This is the level above the `Lane` transport contract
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
