# The lane pty supervisor (RS-pty-supervisor)

A lane that ddflow runs through the headless driver talks over pipes the supervising process owns: if
that process dies, the pipes close and the lane is not reattachable. A lane that needs a terminal (a
full-screen agent, a shell) and must outlive the control agent that started it runs under its own
small daemon instead: the **pty supervisor**. It forks the lane's command on a pty it owns, writes every
output byte through the lane's io log ([lane-io-log.md](lane-io-log.md)), and serves a private Unix
socket so a control agent, a person or a later control agent can attach, detach, resize, send text,
signal and read the state. It is a dtach/abduco/shpool-style design in about a thousand lines of
plain Python, not a terminal emulator and not a multiplexer.

    ddflow lanes pty <lane> --cmd "claude --resume ..."   start a supervisor running the command (command line only)
    ddflow lanes pty <lane>                              state and the newest frames of the io log
    ddflow lanes pty <lane> --attach                     interactive session (detach: Ctrl-backslash)
    ddflow lanes pty <lane> --text "continue"            send text (a carriage return is added)
    ddflow lanes pty <lane> --kind redraw                SIGWINCH: a full-screen program repaints
    ddflow lanes pty <lane> --kind stop                  SIGTERM to the lane's group, SIGKILL after the grace

MCP: `ddflow_lanes view=pty lane=<lane>` with `text` (send) or `kind` (`stop`, `redraw`, `status`); an
action on the existing tool, no new tool is listed. Starting and attaching are command line only.
The `pty` backend of the `Transport` port (`ddflow.adapters.transport.TRANSPORTS["pty"]`,
`services/lanes/transport_pty.py`) maps start, signal, observe, copy_in, copy_out and cleanup onto it.

## Ports and adapters (RS-pty-ports)

The supervisor, its client and its daemon are plain logic over five ports and import no `os`,
`socket`, `termios` or `selectors` (a test pins it; rule r-hexagonal-clean-architecture):

| Port | What it is | Default adapter | Fake | Page |
|---|---|---|---|---|
| `Pty` (+ `PtySession`) | start a command on a pty; read, write, resize, signal, poll | `OsPty` | `FakePty` (a scripted echo child) | [adapters/pty.md](adapters/pty.md) |
| `Terminal` | the person's terminal: typed input, screen, size, resize, raw mode | `OsTerminal` | `FakeTerminal` | [adapters/pty.md](adapters/pty.md) |
| `Detach` | the daemon's fork, its stdio and its stop handlers | `OsDetach` | `FakeDetach` | [adapters/pty.md](adapters/pty.md) |
| `Endpoint` (+ `Listener`, `Stream`) | a private duplex byte stream between two local processes, several adapters by name | `UnixEndpoint` (`unix`) | `FakeEndpoint` (in-memory pairs; partial send, full buffer, EOF, error) | [adapters/duplex.md](adapters/duplex.md) |
| `Poller` | wait until a source can be read or written | `OsPoller` | `FakePoller` | [adapters/poller.md](adapters/poller.md) |

`services/ptysup/wiring.py` is the one place the defaults are chosen: `daemon.serve(spec, ports=...)`
and the client functions (`endpoint=`, `terminal=`, `poller=`) take their own. A Windows pty (ConPTY)
is a new `Pty` adapter; a TCP, TLS, SSH-tunnel or WebSocket transport is a new `Endpoint` registered
in `ENDPOINTS`; neither edits the supervisor, the wire protocol, the knobs or the `lanes pty` surface.
`Supervisor.step(timeout)` is one pass of its loop, so `tests/test_pty_supervisor_fakes.py` drives a
supervisor on fakes with no descriptor, socket or wait (a client that does not read, a partial send, the
last output of a dying child, a takeover's order, every timer on a fake clock); the real-process
tests in `tests/test_pty_supervisor*.py` stay as the integration check.

## What it guarantees

- **The lane is never blocked by a missing viewer.** A pty nobody reads fills and blocks the child.
  The supervisor reads the master always; each chunk goes to the replay ring, the io log and every
  attached client's queue. A client that does not read is disconnected once `client_buffer_bytes` are
  queued for it (it can reattach and replay); the lane never waits for it.
- **It outlives its launcher.** It starts in a systemd scope of its own (`systemd-run --user --scope
  --unit ddflow-job-...`, the same plan and the `[lanes] job_unit` knob as detached jobs,
  [lane-unit](../guide/workflow.md)), double-forks, and lives until its lane ends. A control agent that
  is killed, a restarted `claude-rc` unit and a lost SSH session leave it running.
- **It never outlives its lane.** When the child exits it drains the pty, writes the exit frame (the
  code, or the signal), writes `state.json`, tells attached clients, lingers `exit_linger_s` and ends,
  removing its socket. If the supervisor itself is killed the pty master closes and the kernel hangs the
  lane up: there is no orphaned lane without its supervisor.
- **It ends with its socket.** When the lane's `pty` folder has been deleted, its socket went with it and
  nobody can attach or stop the lane, also not when the folder is made again. After `stop_grace_s`
  without the socket and with nobody attached, the supervisor stops the lane as `--stop` does. The death
  of the lane's owner alone stops nothing. Until it has ended, a new start of the lane in the same
  work directory is refused and says so: two would write one io log. A work directory that was deleted as
  a whole and made again shares nothing with the old one, and its lane starts at once.
- **One writer.** The first `rw` attach holds the writer lease (the lane's terminal size follows it); a
  second `rw` is refused with the holder's name; any number of `ro` clients up to `max_clients` read.
  A `ctl` connection (signal, redraw) takes no lease. The lease is freed when the holder disconnects.
- **Ownership is fenced at the supervisor.** The supervisor starts with the lane's owner and epoch
  ([lane-owner.md](lane-owner.md)). A hello with a lower epoch is refused ("stale epoch"); the same epoch
  from another owner is refused; a higher epoch (an adopter, after `ddflow lanes adopt`) raises the
  floor, disconnects every client of an older epoch (the old writer lease with them) and is recorded in
  the log. The ddflow client also checks the event log before connecting and refuses a fenced control
  session there. A caller that states no epoch (epoch 0: a person at a shell, or `[lane_owner] fence = off`) is not
  judged at all, so it is never refused as stale and can always attach; only a stated epoch is compared.
- **Everything is bounded.** The ring, the replay, the per-client queue, the pending input, the packet
  size, the number of clients, the wait for a hello, the start and the grace are knobs; a client that
  breaks the framing is disconnected; the log is the io log's own bounded, rotating, redacted file.

## Where things live

Under the lane's durable work directory (`.ddflow/local/work/<lane>/`, never `/tmp`): `io.jsonl` (the
log), and in `pty/` (0700): `pty.sock` (0600; a peer of another user is refused by SO_PEERCRED),
`spec.json` (what to run; no secret values, the variables are named), `state.json` (supervisor pid and
start time, child pid, owner and epoch, exit code or signal, log head; what a reader uses when the
supervisor is gone) and `supervisor.log`. A long repository path works: the socket is reached through
an open directory descriptor when the path is longer than a socket address allows. The detach key is one control character (one byte, so it cannot be split across reads); input typed after it in the same read is dropped. Transport
`cleanup` stops the supervisor and removes `pty/`; the io log is a durable record and stays.

## What is in the log, and what is not

Output frames are `out/pty` (the raw terminal text, escape sequences included, one frame per line;
an unfinished line such as a prompt is written after `idle_flush_s` of silence). The supervisor writes
`start`, `marker` (attach, detach, owner floor raised, signals, stop requested) and `exit` meta frames.
**Input is not captured by default** (`log_input = false`): a password typed with echo off never appears
in the output, so no redaction could find it. Each attach and detach still records who and how many
bytes. With `log_input = true` typed bytes are written as `in/pty` frames, redacted first like output.
Secrets ddflow injected into the lane's environment are redacted from the output by value, and the
session's secret patterns apply. `ddflow lanes log <lane>` renders it within a token budget, `--check`
walks the hash chain; the supervisor anchors the head in the committed event log every
`anchor_interval_s` and at the end.

## Limits, said plainly

- **No terminal emulation.** Replay on attach is the raw bytes of the ring (`replay_bytes`). A
  full-screen program that redrew itself since the oldest kept byte can show stale state, so an attach
  also sets the pty to the writer's size and sends SIGWINCH (`redraw_on_attach`); programs that repaint on
  it recover, others do not. The io log is the durable, exact record; the screen is not.
- **Not a reboot.** The supervisor and its lane die with the host, with `systemctl stop user@<uid>` and
  `loginctl terminate-user` (every scope goes). Only a system service with `User=` outlives those, and
  installing one is the operator's call. After a restart the boot-id resume and the maintenance protocol
  apply: the lane is resumed from its transcript, and the io log up to the crash is read with
  `ddflow lanes log`.
- **Same user only.** The socket is reachable by processes of the same user: a process of that user that
  claims a higher epoch is accepted (the fence stops stale owners, not a hostile same-user process).
  The ddflow client takes the epoch from the event log; a person's attach is never judged.
- **Linux and macOS.** POSIX ptys and `SO_PEERCRED` (Linux); elsewhere `available()` says why not.
- **tmux** remains a possible later backend (CP-backend-tmux); this one has no panes, windows or
  scrollback of its own.

## Knobs

`[pty_sup] enabled, rows, cols, ring_bytes, replay_bytes, redraw_on_attach, max_clients,
client_buffer_bytes, input_buffer_bytes, max_packet_bytes, hello_timeout_s, idle_flush_s, log_input,
detach_key, stop_grace_s, exit_linger_s, start_timeout_s, call_timeout_s, anchor_interval_s`, and the io log's own
`[lane_io]` caps ([configuration guide](../guide/configuration.md)). Set them in `.ddflow/config.toml`,
with `ddflow config pty_sup.log_input true`, through the MCP `ddflow_config` tool, or ask your agent:

- "Start lane rs-9 in a pty so it survives my restart."  (it runs `ddflow lanes pty rs-9 --cmd ...`)
- "What is that lane showing right now?"  (it runs `ddflow lanes pty rs-9`)
- "Tell it to carry on."  (it runs `ddflow lanes pty rs-9 --text "carry on"`)
- "Keep what I type to lanes in the log too."  (it sets `pty_sup.log_input` to `true`)
