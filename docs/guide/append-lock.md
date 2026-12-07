# The event-log append lock: fair, and it names its holder

Every write to `.ddflow/events/` takes the exclusive flock `.ddflow/events.lock`
(`[log].lock_timeout_s`, default 30 s, is how long a writer waits for it). Under load many
processes (lanes, the MCP server, `update`, `claim`, `gate run`) queue on it.

**Order.** Waiters are served first in, first out. A writer that finds the lock busy takes a
ticket, a file in `.ddflow/local/events.lock.q/` named by arrival time that it holds a flock
on; only the oldest live ticket may try the lock. A writer that finds no line and a free lock
takes the lock directly. The wait is still bounded by `lock_timeout_s`, counted from arrival.

**Crashes.** A ticket is held by a flock, so a waiter that dies loses it with the process and
the next scan removes the file; a holder that dies releases the kernel lock. Nothing needs
manual cleanup. If the queue directory cannot be used (read-only tree), the wait falls back
to the plain polled lock and still works.

**Timeout text.** `AppendLockTimeout` names the holder (pid and command from the kernel,
plus the agent and how long it has held the lock from the holder note
`.ddflow/local/events.lock.holder`, ignored when its pid is dead or reused) and how many
writers are in line.

The event log stays the only source of truth: the lock file stays empty, no event or its order
changes, and the files under `.ddflow/local/` are git-ignored, machine-local and disposable.
