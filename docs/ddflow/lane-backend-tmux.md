# The tmux lane backend

A lane held in a tmux pane (CP-backend-tmux): the `tmux` entry of the lane-backend registry
(`ddflow/api/lane_backend_tmux.py`, interface in [lane-backend.md](lane-backend.md)). It is for a person or
a controller that wants a lane they can attach to (`tmux -L <socket> attach -t =<lane>`) and steer
by typing, on top of the same supervised lane the `spawn` backend starts.

## Verbs

| verb | what it does |
|---|---|
| `start` | The spawn engine's whole gate (kill file, `spawn.enabled`, a template a person approved at its digest, the caps, the claim, the registry), then the lane's supervisor is started inside a new tmux session named by the LANE ID. The pane's output is piped to the lane's log from the first byte (the pane command waits for one Enter until the pipe is attached). The handle is recorded as the `tmux/target` foreign id (`<socket>:<lane>`). No tmux program: `unavailable`, and nothing is claimed. |
| `steer` | Types one printable line into the pane (`send-keys -l`, then Enter), at most `spawn.tmux_steer_max_bytes`. A newline or control character is refused (it would be a key press). The answer says the text was typed; read the effect with `report`. |
| `report` | The last `spawn.tmux_capture_lines` lines of the pane (`capture-pane`), padding dropped, secrets masked. When the session is gone it reads the lane's log, so a finished lane still reports (`source: log`). |
| `logs` | The tail of the lane's log (the pipe's file), masked. |
| `status` | The engine's status, plus `tmux: {target, alive}`. |
| `stop` | The engine's stop (the supervisor is signalled; its end record is written). A session left by a supervisor that is already gone is killed. |

## Safety

- A private socket per project (`<spawn.tmux_socket_prefix>-<8 hex of the path>`, `tmux -L`): no call reaches a
  person's own tmux server. Targets are exact (`=name`), so a lane id that is a prefix of another never matches it.
- The tmux program is reached only through the `Tmux` port ([adapters/tmux.md](adapters/tmux.md)); tests run on
  `FakeTmux`, and the port's conformance cases run against a real tmux on a throwaway socket when one is installed.
- `spawn.tmux_scope` (default none) is an argv prefix for the command that starts the server, for a site that
  wants the server outside the lane's process group (a server started from a lane shell dies with it).
  tmux survives the loss of a controller or session, not a reboot or a user-manager stop.
- The pane holds the lane's SUPERVISOR, which drives the agent through its own stream. Typed text therefore
  reaches the lane as far as that process reads its terminal; the per-lane IO log, not tmux logging alone,
  stays the capture path for a restored agent.

## Ports and adapters

New port `Tmux` (`ddflow/adapters/tmux.py`: default adapter `TmuxCli`, fake `FakeTmux`): the one place a tmux
process is run. The pure planning (names, targets, argv, text checks) is `services/lanes/tmux_plan.py`; the
backend (`api/lane_backend_tmux.py`) reuses the spawn engine (`api/spawn_run.py`, through its launcher seam),
the lane registry, the foreign-id writer, `adapters.fsio` for the log tail and the redaction engine for output.
No network, no clock and no environment beyond the knobs below.

A tmux call that times out or cannot run is reported as such (`failed`, or `alive: null` in `status`); only
tmux's own "no such session / no server" answer means the session ended and selects the log.

## Known limits

- `spawn.tmux_scope` defaults to none: a server started from a lane shell then lives in the lane's cgroup and can
  die with it on a user-manager stop. A site on systemd sets the scope prefix (`systemd-run --user --scope`); ddflow
  does not guess the init system.

## Knobs

`spawn.tmux_binary`, `tmux_scope`, `tmux_socket_prefix`, `tmux_columns`, `tmux_rows`, `tmux_steer_max_bytes`,
`tmux_capture_lines`, `tmux_log_tail_bytes`, `tmux_timeout_s` (`ddflow config --explain spawn.tmux_binary`).
