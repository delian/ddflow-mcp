# Lane conformance

Code: `ddflow/services/swarm/conformance.py` (grading and the live run), `conformance_io.py`
(the stored level). Decision D-swarm-answers; research `research/swarm-orchestration.md` 7.3.

A lane is trusted with real items only at the level it passed. The run uses a stub agent on
stub endpoints and never a real key. Levels, each counting only when all below it passed:

| level | name | passes when |
|---|---|---|
| 1 | launch | the lane starts, emits `started`, stops cleanly |
| 2 | claim | a claim tool call that did not fail |
| 3 | heartbeat | a heartbeat tool call that did not fail |
| 4 | gate_record | a gate call (action record) that did not fail |
| 5 | hook | the caller's hook probe says the pre-tool hook fired (SW-lane-hooks) |
| 6 | lease_stop | the lane stops within `conformance_lease_wait_s` of its lease being revoked |
| 7 | tool_accuracy | at least `conformance_min_accuracy` of its calls are lean-core calls without error |

A check that could not run (no `tool_events` capability, no probe, fewer than
`conformance_min_calls` calls, lane gone before the revocation) is `unavailable`: the climb
ends and it is never recorded as passed.

```
rep = conformance.run(name, driver, spec, Params.from_config(cfg), hook_probe=..., revoke=...)
conformance_io.save(root, rep)                      # .ddflow/local/lane-levels.json
conformance.admits(conformance_io.load(root, name), needed, params)   # what SW-launch asks
```

Knobs `[swarm]`: `conformance_min_accuracy`, `conformance_min_calls`, `conformance_idle_s`,
`conformance_lease_wait_s`, `conformance_tools`, `conformance_max_age_s` (a level expires).

## Coordination fault suite

`tests/test_coordination_faults.py` runs a faulty worker (a script or `FakeLane`, never a model
or the network) through the lane driver, the lane ledger and advisor, the lease, the lane hook
and the conformance run. The faults are the rows of `tests/fixtures/lane_driver/faults.jsonl`:
what the worker does, the status the driver records, the next call the advisor prints, and the
`end_class` the lane's end will carry once `XA-lane-end-record` lands (its closed vocabulary).
Each fault must reach a recorded outcome inside a bound, leave no process, home or endpoint
slot behind, and never turn `unavailable` into `passed`.

| fault | recorded outcome today | next call |
|---|---|---|
| lost worker (SIGKILL) | status `failed`, exit code -9; lease lapses to `stopped (reason unknown)` | `ddflow lanes brief <lane>` |
| crash mid-stream, auth exit, model exit | status `failed` with the descriptor's exit meaning | `ddflow lanes brief <lane>` |
| quota exhaustion | status `failed`, `limit` (`exit_code` or `message`) and the reset text | `ddflow lanes brief <lane>` |
| missing key variable | `start` answers `failed` naming the variable; no process, no home | export it, start again |
| stream garbage, partial write | counted as `skipped`, never an event, never a crash | none |
| exits 0 without a result | status `exited` with the no-result `detail` (`Bda514554ae`); the lease lapses to `stopped (reason unknown)` | `ddflow lanes brief <lane>` |
| silence past idle | the event read returns at `idle_s`, status `running`; the stop ends it | stop the lane |
| ignores cancel | `interrupt` and terminate are ignored; the stop kills the group after its grace | none |
| duplicate launch | the endpoint slot refuses the second launch before any process or home exists; the slot is free after the first stop | none |
| double claim | refused naming the holder and alternatives | `ddflow wait --item <item>` |
| lease lapse while running | lane sheet `stopped`; the lane hook refuses every write | `ddflow lanes brief <lane>` |
| write outside the lease | hook refusal naming the options | `ddflow wait --lease <glob>` |
| torn or unreadable lease snapshot | rebuilt from the log and the call judged as usual; a stale or newer one is allowed with the fixed "not checked" sentence | none |

`FakeLane` scripts two faults that need no process: `hang=True` (the script ends, the lane never
does) and `ignore_stop=True` (`stop` answers `failed`, the lane keeps running).

Known gaps are named in the `defect` field of the fixture rows (the table above is what passes today) and are not asserted as passing: the swarm launch tick drops
the lane handle (`AD-launch-handle-guard`); `budgetstop.enforce` has no caller
(`LB-lane-budget-stop`); the `lane.ended` record (`XA-lane-end-record`, `services/lanes/ended.py`) exists but no supervisor loop calls `ended.record` yet. Not covered yet:
a worker that spawns a worker and a faulty ACP agent (they need `XA-spawn-run` and `XA-acp-lane`).
