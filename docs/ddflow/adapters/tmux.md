# Adapter family `tmux`

Port: **Tmux**, declared in `ddflow/adapters/tmux.py` and marked `@port` (CP-backend-tmux).

One call, `run(socket, args, timeout_s=...)`: run one tmux command on a PRIVATE server socket (`tmux -L <socket>`) and answer a `TmuxResult` (`code`, `out`, `err`, `available`). Every call names a socket, so none reaches a person's own tmux server. A missing program is `available=False` (code 127), a timeout is code 124; neither is ever read as a pass. `scope` is an argv prefix placed before the command that may start the server (`new-session`), so a site can start it outside the lane's process group.

- **Default adapter:** `TmuxCli` in `ddflow.adapters.tmux`, over `adapters.proc.capture`.
- **Fake:** `FakeTmux` in `ddflow/adapters/fakes/tmux.py`: servers as dictionaries, the exit codes tmux gives, `emit` and `end` to play a pane; nothing is executed.
- **Conformance cases:** tests/test_adapter_tmux.py (the real half runs on a unique throwaway socket it kills, and is skipped when there is no tmux).
- **Caller:** the `tmux` lane backend (`ddflow/api/lane_backend_tmux.py`, [lane-backend-tmux.md](../lane-backend-tmux.md)).

The pattern is in [README.md](README.md).
