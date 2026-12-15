# `recover --apply` acts on your own lanes only

`ddflow recover --apply` (and `--all --apply`, and the `ddflow_recover` MCP tool) expires or
resumes a lapsed lane only when the lane is **yours**. The automatic recovery pass has worked
this way since `[recover].owners` was added; the explicit command now follows the same default.
The rule is one function, `ddflow/services/recovery_scope.py`, over the lane owner records
(`lane.owned`) and the controller registry (`docs/ddflow/coresident-agents.md`).

## What counts as yours

A lane is yours when its owner record (`lane.owned`) names a coding agent and this clone, and
either that agent is the one you run under or the lane's holder is your own agent name
(`--agent`, `DDFLOW_AGENT`).

It is **skipped**, never taken, when:

- no coding agent is on record for the lane (it is proposed, not taken);
- another coding agent, or another clone, owns it;
- it is the agent of a user-run session (controller role `user`): its user decides when it lets
  go.

Effects that bind no lane (ending a dead job, recording an unavailable gate, requeueing an
orphaned merge-queue entry) are not lane-owned and still run.

## What you see

Every skipped lane is named with the holder and why, in the prose (`Skipped, not your lane`) and
in the result: `skipped` (and the same rows in `applied_rows` with `applied: false`). Nothing
about a skipped lane changes; `ddflow recover --all --plan` still lists it.

## Widening it

| Route | How |
|---|---|
| One call | `ddflow recover --apply --owners any` (MCP: `owners: "any"`) |
| Standing | `[recover].owners = "any"` in `.ddflow/config.toml` (CLI `ddflow config --set recover.owners '"any"'`) |

`any` also takes a user-run session's agent, so use it only for a lane you know is dead.
`--owners own` forces the default when the knob is `any`. An unknown value means `own`.

The automatic pass keeps its extra rule: it also needs the owner provably dead on this host.

## Ports and adapters

No new port. The scope decision is a service (`services/recovery_scope.py`) that only reads: the
event log through the existing `OW.latest` owner records, the controller registry
(`services/controllers.py`, via `api/controllers.standing`), the clone and process identity
through `owner_scope.me`, and the harness the caller runs under through
`recovery_trigger.current_harness` (the `adapters.env` snapshot). It takes no clock and does no
IO of its own; the apply stays in `services.recovery`, under its flock and kill switch. The CLI
option and the MCP parameter are one declaration (`surfaces/declared/reporting.py`), so every
coding agent and a remote MCP client see the same behaviour.
