# Lane foreign ids

A lane has one ddflow identity. Handles another system gave it are *foreign ids* recorded on that lane
(CP-foreign-ids): a control plane's agent id, a harness or native session id, a terminal handle, a tmux
target. A control-plane session is a lane, never a second identity.

## Record

`ddflow lanes foreign <lane> --backend <backend> --kind <kind> --text <value>` (MCP: `ddflow_lanes`
view `foreign`) writes one `lane.foreign_id` event (`backend`, `kind`, `value`; subject = the lane).

- `backend` is the lane backend that owns the handle and `kind` what it names. Both are plain tokens
  (`a-z0-9._-`, 1 to 40 characters) the backend chooses: `paseo`/`agent-id`, `tmux`/`target`,
  `orca`/`terminal`, `claude`/`session-id`. There is no closed list, so a new backend needs no code.
- A later record of the same backend and kind replaces the earlier one; the same value again writes
  nothing. A lane keeps its newest `[lanes].foreign_ids_max` (default 16; 0 keeps all).
- A lane owned by another controller, or holding a live lease with no verified controller, refuses.

## Trust

The value is data from another system. It is checked on write (one line, at most 200 characters, no
spaces, quotes, backticks, angle brackets or control characters) and again on read: a record that fails
the check is skipped, never shown. A value the redactor would change (a secret, a private path) is
refused. ddflow never opens, runs or uses a value as a path; it only displays it.

## Where it shows

`ddflow lanes` prints `  <lane>: foreign backend/kind=value, ...` under the table; `--json` carries
`foreign_ids` (a list of `backend`, `kind`, `value`) on each lane. A lane that has only foreign ids is
listed. The ledger is a pure replay of the log, folded into no other state.

Registered per SE-event-registry in `ddflow/templates/events/lane_foreign.toml`; retention is the
event log's own. The backend interface (CP-backend-iface) records the ids its backend returns through
the same call (`api.lane_foreign_id`).

## Ports and adapters

No new port. The write (`api/lane_foreign_ids.py`, the API layer) reuses the event log, the clock and
the lane-owner check (`services/lanes/owner.py`) that `lanes assign` uses. `services/lanes/foreign_ids.py`
(services layer) is a pure replay with no I/O, clock or environment access; `core/handlers/lane.py`
folds the kind into nothing. The surface only declares the `foreign` view in `surfaces/declared/lanes.py`.
