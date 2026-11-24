# Adapter family `poller`

Port: **Poller**, declared in `ddflow/adapters/poller.py` and marked `@port`.

Waiting for readiness is an operating-system call, so a loop that serves several sources (the pty
supervisor: a pty, a listener, clients; an attach: the terminal and a stream) asks a `Poller`:
`register(source, events, tag)`, `modify`, `unregister` and `wait(timeout)`, which returns the `(tag,
events)` of each ready source. `READ` and `WRITE` are the event bits. A source is anything with a
`fileno()`; the handles the other ports hand out (`PtySession`, `Stream`, `Listener`, `Terminal`) all are.

- **Default adapter:** `OsPoller` over `selectors` (epoll, kqueue or poll).
- **Fake:** `FakePoller` in `ddflow/adapters/fakes/poller.py`: it asks each registered source for its
  `ready()` bits (the other fakes have one), never waits, and advances an injected clock by the timeout
  when nothing is ready, so a timer-driven loop makes progress with no real time.
- **Conformance cases:** `tests/test_adapter_poller.py`.

The pattern is in [README.md](README.md).
