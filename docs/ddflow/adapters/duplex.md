# Adapter family `duplex`

Port: **Endpoint**, declared in `ddflow/adapters/duplex.py` and marked `@port`; a multi-adapter family
keyed by `name` in `ENDPOINTS` (`ddflow/adapters/registry.py`).

A private, ordered, duplex byte stream between two local processes: `listen(address)` makes a
`Listener` whose `accept()` returns `Stream`s (None when nobody waits, never a wait), and
`connect(address, timeout)` makes one. A `Listener` says whether its address still leads to it
(`reachable()`: not when its socket file was deleted or is another listener's, None when that cannot be
told), and closing it removes
only its own file. A `Stream` has `recv(size, timeout)` (None = nothing in time,
b"" = the peer closed), `send(data)` (the bytes taken now, 0 = it would block), `send_all(data, timeout)`,
`peer_is_me()` (False when the peer cannot be identified: refused, never trusted), `fileno()` and `close()`.
A broken stream raises `StreamError` (an `OSError`). What goes over it (the length-prefixed packets of
`services/ptysup/wire.py`) is the services' business.

- **Default adapter:** `UnixEndpoint`, registered as `unix`: a Unix-domain socket made 0600 (bound under
  umask 0177) in a directory its caller keeps 0700; a symlink is never followed; a stale socket file of a dead
  server is replaced and a live one is not; the peer is checked with `SO_PEERCRED`; a path longer than a socket
  address allows is reached through an open directory descriptor, so a linked worktree's long path works
  without `/tmp`.
- **Fake:** `FakeEndpoint` / `FakeStream` in `ddflow/adapters/fakes/duplex.py`: in-memory pairs with a
  `capacity` (room unread at the peer), a `chunk` (the most one send takes: a partial send), `trusted`, an
  `error` to break the stream and a peer `close` that reads as the end after the data.
- **Conformance cases:** `tests/test_adapter_duplex.py`.
- **Adding a transport:** TCP, TLS, an SSH tunnel, a WebSocket or a Windows named pipe is a new class with a
  `name`, registered in `ENDPOINTS` from its own module; the supervisor and its clients take an `Endpoint`
  and do not change.
- **Ratchets:** the `socket` module is imported only here (`.importlinter` http-home baseline,
  `tests/test_arch_deps.py`, `tests/arch_baselines/arch_interfaces.txt`).

The pattern is in [README.md](README.md).
