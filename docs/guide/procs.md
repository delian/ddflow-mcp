# The process ledger and reaper

ddflow starts processes: lane children, gate and suite runs, companion daemons, pty
supervisors. When the one that started them dies, they can outlive it. The **ledger** records
what ddflow started and who owns it; the **reaper** stops the ones whose owner is gone. The
boundary is **ownership, never a command pattern**: ddflow stops a process only if its own log
says ddflow started it.

## What is recorded

Each `proc.started` event carries the process's identity as the kernel gives it: **boot id +
pid + start time** (a recycled pid has another start time, and another boot is another machine
life), its command line, working directory and process group, what started it (`kind`: lane,
gate, ci, companion, pty), its owner (a lane, session or item, and the owner's own pid and
start time), the scope unit if any, and a **lifetime class**:

| lifetime | meaning | an orphan when |
| --- | --- | --- |
| `ephemeral` | ends with its owner: a gate, a suite, a lane's child | its owner process is gone |
| `durable` | outlives its owner on purpose: a detached job | older than `[procs].max_age_s` (0: never) and its owner is gone |
| `shared-daemon` | serves several owners: a companion daemon | older than `[procs].max_age_s` (0: never) and its owner is gone |

`proc.ended` closes an entry whose process is known to be over (it ended, its pid was recycled,
the machine restarted). `proc.reaped` records a reap. The ledger is a pure function of the log
(`ddflow/services/procs/ledger.py`); `ddflow procs` shows the open entries.

A writer takes the identity from `/proc` through the `ProcControl` port, not from the caller, and
refuses a process that is not running. **Which spawn sites record themselves** is not part of this
page yet: the writer exists (`ledger.record_started`, and `--record` for a caller) and the sites are
wired by the containment port (PC-containment-port), so today the ledger holds what a caller records.

## Using it

```
ddflow procs                  # the open entries and what is true of each now
ddflow procs --orphans        # only those whose owner is gone
ddflow procs --reap           # stop those (SIGTERM, grace, SIGKILL)
ddflow procs --lookalikes     # also list unrecorded companion-daemon lookalikes
ddflow procs --record PID --kind job [--lifetime durable] [--owner-pid N]   # record one you started
```

`--record` writes a `proc.started` for a process the caller started: it must be a **descendant of
this process or of its parent** (the shell or agent that ran the command), so no one can enrol an
unrelated process into what the reaper may stop. `--owner-pid` names the process whose death makes
it an orphan; it vouches for nothing.

MCP: `ddflow_view action=procs` with `orphans`, `reap`, `lookalikes`, `record`, `kind`, `lifetime`, `owner_pid`. Exit `0` fine, `2` when
`--reap` found nothing to do (never read as success), `3` when `[procs].reap` is `off`.

## What the reaper never does

- It signals only an entry of the ledger, and re-reads the identity **at the moment of the
  signal**: another start time (a recycled pid), another boot, another command line, or a
  process that is gone is **not signalled**. A recycled pid or a gone process is only closed in
  the ledger.
- It never stops a process whose owner is alive, however old.
- It never signals this process, pid 1, or this process's own group. The process group is
  signalled only when the entry says ddflow made the group for it and the process still leads
  that very group.
- It never matches by name. A process that merely looks like a companion (`--lookalikes`) is
  **listed, not stopped**: ddflow prints its pid, command and working directory and leaves the
  decision to a person.
- It is bounded: `[procs].max_per_pass` stops per run, `[procs].grace_s` between TERM and KILL.
- Nothing reaps by itself unless the operator opts in (`[procs].reap = auto`, below); by default a person or an agent asks for it.

## Configuration

`[procs]` (file, `ddflow config`, `--local`, `DDFLOW_PROCS_*`, MCP `ddflow_configure`):

| knob | default | |
| --- | --- | --- |
| `reap` | `request` | `request`: reaping on `ddflow procs --reap`; `auto`: also one pass inside `ddflow cleanup --apply`; `off`: never |
| `grace_s` | 5 | seconds from SIGTERM to SIGKILL |
| `max_per_pass` | 20 | stops per run |
| `max_age_s` | 0 | age after which a durable or shared-daemon process whose owner is gone, or a process with no owner process, is an orphan (0: never) |
| `lookalike` | `["roborev daemon"]` | command-line fragments `--lookalikes` names |

## Ports and adapters

Reading a process and signalling it go through the `ProcControl` port
([adapter page](../ddflow/adapters/proccontrol.md)); the unrecorded-lookalike list uses the
`ProcTable` snapshot (`procscan`). Both have fakes, and the tests never signal a real process:
`tests/test_procs_reaper.py` runs on `FakeProcControl` and a fake clock.

## Platforms

Linux reads `/proc`. A host without it reports every process as not confirmable, which the reaper
reads as "gone/unknown", never as "safe to signal": it signals nothing it could not verify.

## Suite scopes are stopped when their stage ends

A ci or unit_tests suite runs in a transient systemd user scope (`[ci].suite_scope`). When a stage
ends, by any path (it passed, failed, timed out or raised), ddflow stops THAT stage's scope
(`ScopePlan.release`, through the `ScopeControl` port: [adapter page](../ddflow/adapters/scopecontrol.md)),
so a child that left the process group (`setsid`) does not live on to the wall-clock cap. The
owner watcher does the same when the suite's group is gone or the owning process died, which no
in-process code can do after its own death. A run started inside a scope ddflow made (a detached job,
a lane) binds its suite scope to that one (`BindsTo=`): when that scope is stopped or ends, the
watcher ends with it, and systemd stops the suite scope.

What it will never stop: a unit name the plan did not hand to a stage, and any name that does not
start with `ddflow-ci-` or `ddflow-job-` (the port refuses it, and so does the watcher script).
Nothing is matched by process name. The gate evidence lists the stopped scopes (`stopped`).

## Containment tiers

`ddflow procs` (MCP: `ddflow_view action=procs`) ends with the containment this
host can give and what each lifetime class would get:

| tier | what | when |
| --- | --- | --- |
| 3 | transient systemd user scope | `systemd-run` and a user bus |
| 2 | delegated cgroup (`cgroup.kill`) | the process's cgroup is writable |
| 1 | subreaper supervisor | Linux |
| 0 | process group and owner watcher | POSIX |

An ephemeral process takes the best tier and is torn down with its owner; a shared daemon takes
the best tier but is not torn down with a caller; a durable process is never contained.
`[procs].containment_floor` (default 0) is the least tier a spawn accepts: a host below it
refuses with the tier it has, never a silent fallback. The tiers are decided in one place,
`ddflow/adapters/contain.py` ([the contain adapter](../ddflow/adapters/contain.md)).

## The automatic pass (opt-in)

With `[procs].reap = auto` (never the default; ddflow does not set it for you) `ddflow cleanup --apply`
first runs one pass of the same reaper as `ddflow procs --reap`: ledger-only (a process of unknown
origin is never touched), the identity (boot id, pid, kernel start time, command line) read again
right before every signal, at most `[procs].max_per_pass` stops per pass with the rest left for the
next, each stop recorded as `proc.reaped`. It TELLS: one line per process in the `cleanup` output
and in the calling agent's inbox, so a stop nobody asked for in that call is never silent. In
`request` and `off` it does nothing and does not read the ledger. Plain `ddflow cleanup` (no
`--apply`) and `ddflow doctor` never stop anything.
