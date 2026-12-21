# The unattended resumer (`[autodrive] resume`)

A lane that stops with unfinished work (turn ended during a job, expired heartbeat, dead
supervisor) should not wait for a control session to notice. `ddflow/services/autodrive` folds
the RESUME LANES plan (`services/resume_plan`, no new stored state) into one verdict per lane:

| `[autodrive] resume` | effect |
| --- | --- |
| `off` | nothing is read |
| `advise` (default) | the verdicts are reported; nothing is adopted, started or written |
| `auto` | each resumable lane of this controller is adopted (`lane.owned` adopt, a compare-and-swap on the owner epoch: a second controller loses and launches nothing) and relaunched under the SAME name |

A lane is skipped, with its reason, when: its owner lives in another session (`PEER_LIVE`) or
another controller owns it; it holds a dirty tree or finished unmerged work (a person decides);
dispatch is paused (a pause drains); its item waits on an approval or on a held glob (`ddflow
wait`); its retry budget (`retries` in `window_s`) is spent or its backoff (`backoff_s`, doubling)
has not elapsed; or `lane_cap` (running plus resumed, default 5) or `per_tick` is reached.

Every decision is a `lane.resume` event with `actor = autodrive` and the attempt number. A spawned
lane is relaunched with `spawn resume` (which refuses a live lane); a harness-native lane is adopted
and the record carries the launch text for the control session. Nothing is ever killed.
Entry point: `ddflow.api.autodrive_resume.tick`. It is not yet called by a scheduler or verb (follow-up: register it on the schedule tick's automatic calls or add it to the dispatch tick); `[recovery] session_start = off` does not disable it, `[autodrive] resume` does.

## Ports and adapters

- Reused ports: `adapters.clock.Clock` (fake `FakeClock`); the owner-epoch adopt of
  `services/lanes/owner` and the spawn registry/`spawn resume` as the default adapters.
- New ports (`services/autodrive/act`, application layer): `LaneRegistry` (facts, `live`, fenced
  `adopt`), `Launcher` (start a lane under its name), `Ledger` (record a decision row). The plan
  (`services/autodrive/resume`) is pure domain logic. The default adapters live in
  `api/autodrive_resume` (interface layer); tests use fakes.
- Concurrency: one controller at a time reads, adopts and launches, under the same project lock as `dispatch --launch` (`.ddflow/local/dispatch.launch.lock`), so the lane cap is judged and spent in one step; a tick that cannot get the lock does nothing. The per-lane adopt stays a compare-and-swap on the owner epoch.
