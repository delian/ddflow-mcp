# Adapter family `pty`

Ports: **Pty**, **Terminal** and **Detach**, declared in `ddflow/adapters/pty.py` and marked `@port`.
The pty supervisor ([../lane-pty.md](../lane-pty.md)) is plain logic over them and over the
[duplex](duplex.md) and [poller](poller.md) ports: `services/ptysup` imports no `os`, `termios` or
`socket` (rule r-hexagonal-clean-architecture, task RS-pty-ports).

- **`Pty`**: `spawn(argv, cwd, env, rows, cols)` starts a command (an argv list, never a shell line)
  on a pty it owns and returns a `PtySession` handle: `read` (None = nothing yet, b"" = the pty is
  closed), `write` (the bytes taken now, 0 = it would block), `resize`, `signal_group`, `poll` (None
  while running, the exit code, or minus the signal), `process_id`, `fileno`, `close`. `unsupported()`
  says why a platform cannot run one.
- **`Terminal`**: the person's terminal for an interactive attach: `read` typed input, `write` to the
  screen, `size`, `resized` (the window changed), and the `interactive()` scope that puts a terminal in
  raw mode, watches resizes and restores the terminal on exit.
- **`Detach`**: a daemon leaving its launcher: `detach()` (one fork and `setsid`; False in the parent)
  and `redirect(log_fd)` (stdin from /dev/null, stdout and stderr on the log).
- **Default adapters:** `OsPty` (`os.openpty`, `os.login_tty` so the pty is the child's controlling
  terminal), `OsTerminal`, `OsDetach`.
- **Fakes:** `FakePty` / `FakePtySession` (a scripted child: it echoes lines and ends on `exit N`; `emit`,
  `finish`, `die`, `stall_input`, `ignores`; it records what it was given), `FakeTerminal` (a terminal a
  test types into; `resize_to`), `FakeDetach`. Their `ready()` feeds a `FakePoller`.
- **Conformance cases:** `tests/test_adapter_pty.py` (a real pty, a real terminal made from a second
  pty, a real fork in a child process, and the fakes); supervisor logic on fakes:
  `tests/test_pty_supervisor_fakes.py`.
- **Adding a backend:** a Windows pty (ConPTY) is a new `Pty` adapter. The supervisor does not change.

Compatibility: `supported()`, `unsupported()`, `read_nb`, `set_nonblocking`, `listen_unix` and
`connect_unix` keep their old import path in `ddflow/adapters/pty.py` (the module started as free
functions); the socket code now lives in `ddflow/adapters/duplex.py`.

The pattern is in [README.md](README.md).
