# Host resources: the interface and the rules agents follow

An agent reads host pressure from the `host:` line ddflow already puts in front of it, so it
never probes with `uptime`, `df` or `free`. This page is the reference; the user page is
[docs/guide/resources.md](../guide/resources.md) and the port is
[docs/ddflow/adapters/host_resources.md](adapters/host_resources.md).

## The reading

`ddflow resources [--json]` (MCP: `ddflow_view action=resources`, same payload) returns one
`Resources` reading. Every usage figure is a percentage or `null`; `cpu_cores` is the effective core count (the
cpu divisor) or `null`. `null` is **unknown**, never `0`, and `reasons` says why.

| field | where it comes from |
| --- | --- |
| `cpu_pct`, `cpu_cores` | one-minute load over the effective cores: the cgroup v2 `cpu.max` quota, else the scheduler affinity, else the cpu count |
| `psi_cpu`, `psi_io`, `psi_mem` | `some avg10` of `/proc/pressure/{cpu,io,memory}`; unknown where the kernel has no PSI |
| `mem_available_pct` | `MemAvailable / MemTotal`, clamped by the tightest cgroup `memory.max` / `memory.current` pair on the path to the root |
| `disk_used_pct`, `inode_used_pct` | worst of the repo, worktree and temp filesystems, deduplicated by device |
| `pids_used_pct`, `fd_used_pct` | cgroup `pids.current / pids.max`; open fds over the soft `RLIMIT_NOFILE` |

Only Linux has the cgroup and PSI readers. Any other platform takes cpu and memory from the
shared host-signals source (`ddflow/infra/signals.py`), still reads disk and inodes where
`statvfs` exists, and reports the rest as unknown. A figure
that cannot be read never raises the level and is never printed as `0`.

## The level

`pressure()` turns the reading into one of `ok`, `busy`, `overloaded`: the worst known
figure sets the level, and the answer names that figure and carries a hint.

| figure | busy | overloaded | default source |
| --- | --- | --- | --- |
| cpu | `[resources].cpu_busy_pct` | `cpu_overloaded_pct` | `0` follows `[schedule.signals.load_per_core]` low and high (x100), so there is one source of truth |
| PSI | `psi_busy_pct` (10) | `psi_overloaded_pct` (30) | |
| memory available | `mem_available_busy_pct` (25) | `mem_available_overloaded_pct` (10) | lower is worse |
| disk, inodes | `disk_busy_pct`, `inode_busy_pct` (85) | `disk_overloaded_pct` (93), `inode_overloaded_pct` (95) | |
| pids, fds | `pids_busy_pct`, `fd_busy_pct` (80) | `pids_overloaded_pct`, `fd_overloaded_pct` (95) | |

## Where an agent sees it

One line, `host: <level> (<hint>) cpu 41% io 3% mem 62% free disk 71% (repo) inodes 12%`,
unknown figures omitted, in: `brief` (before the parallel line), `status`, `lanes`, `next`,
the `claim` result, the `host` field of `ci` and `unit_tests` gate evidence, and `ddflow
doctor` (a note when the level is not ok, plus which figures this platform cannot supply).
It is sampled once per command (a one-second cache). On Linux the readers start no
subprocess and each is bounded to one second; on macOS the shared signals source may run
`vm_stat` and `sysctl` with their own timeouts, and that read is not yet bounded by the
probe (tracked in `RES-hostline-roborev-followups`).
`[resources].surface_line = false` removes the line everywhere.

## What an agent does at each level

- **ok**: work as usual.
- **busy**: run targeted tests only (the tests the change reaches), no full suite, no
  extra parallel lanes.
- **overloaded**: no full suites and no new lanes; finish or park what is running. If the
  hint is `run ddflow cleanup` (disk or inodes), run it before anything else.
- **unknown** (`host: unknown`): the platform could not be read; use the same care as
  `busy` and do not assume spare capacity.

The `ci` and `unit_tests` gates still compute their worker count at run time
(`-n {workers}`, from cores, memory and load): never hard-code `-n`, and never read the
absence of a line as permission to run the whole suite. The whole suite stays with the
scheduled run (`[ci].full_suite_interval_s`).

## What steers and what only advises

The load governor (`[schedule.signals]`) lowers the admission limit, and pauses admission at
a signal's `critical` mark, in both modes: with `parallel = fixed` the limit starts at
`max_parallel_tasks`, may be lowered down to `max_parallel_min` under load and never
exceeds `max_parallel_tasks`; with `parallel = auto` it can also rise up to
`max_parallel_max`. An agent launched by hand is not admitted through that limit at all, so
for it the pressure level is **advisory**: ddflow shows it and the agent is expected to
follow the rules above. (This folds in the lesson `L-load-governor-needs-auto`, whose
"fixed bypasses the governor" wording the code has since superseded, and the decision
`D-agent-test-etiquette`.)
