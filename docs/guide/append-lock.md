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

**Busy replies over MCP.** An MCP client gives a call tens of seconds, so the everyday MCP verbs
(claim, heartbeat, release, gate record and skip, task add, update, bug found, and the decision,
lesson, memory, research and session records) wait at most `[mcp].busy_after_s` (default 10 s, all
their waits together) and then answer

```text
busy: retry in 2 s, lock held by pid 4242 (ddflow gate run T1). Holder: agent lane-a, held 12s. 1 waiting in line. Nothing was written: the same call is safe to repeat.
```

with `busy`, `retry_in_s`, `holder` and `exit: 2` in the result's `_meta`. A lock that one process
keeps is answered before the log is read; a lock that moves from writer to writer is not stuck, so
the call takes its turn in line. Once a call has written an event it is no longer cut short: the
rest waits as long as the log's own timeout. Not bounded: `gate run`, `review`, `merge` and
`complete`, which record work already done, `pause` and `stop`, which save the tree first, the
less common verbs, and the CLI. Reads take no lock. `busy_after_s = 0` turns the bound off. The
bound is on waiting for the lock, not on reading the log, which on a very large log takes seconds
of its own.

The event log stays the only source of truth: the lock file stays empty, no event or its order
changes, and the files under `.ddflow/local/` are git-ignored, machine-local and disposable.

**Arrival.** A writer's place in line is fixed when its ticket is published (renamed into the
queue). A writer that found the lock busy but has not yet published its ticket (microseconds)
can be passed by one that finds the lock free; hidden tickets already being made are honoured.

**Alternatives considered.** A blocking `flock` (no timeout, no notice, kernel-ordered but not
guaranteed FIFO); a lock server or broker (a new always-on process and dependency); a lease
file with a pid (races, and a recycled pid fools it); a sqlite queue (the log must stay the
single source of truth). Ticket files held by flock need no new dependency, free themselves on
a crash, and degrade to the old polled lock where the queue directory cannot be used.
