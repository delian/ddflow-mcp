# Host resources: `ddflow resources`

One normalised, agent-readable picture of host capacity, so an agent never calls `uptime`,
`df` or `free` and misreads a load average of 100 (fine on 192 cores, fatal on 12).

```
ddflow resources [--json]        # MCP: ddflow_view action=resources (same payload)
```

Every usage figure is a percentage or `null`; `cpu_cores` is the effective core count or `null`. `null` means **unknown** (the platform or a reader
could not supply it) and is never `0`; `reasons` names why each unknown field is unknown.

| field | meaning |
| --- | --- |
| `cpu_pct`, `cpu_cores` | one-minute load over the effective cores (cgroup v2 `cpu.max` quota, else the scheduler affinity, else the cpu count) |
| `psi_cpu`, `psi_io`, `psi_mem` | `some avg10` of `/proc/pressure/*`; `null` where the kernel has no PSI |
| `mem_available_pct` | `MemAvailable/MemTotal`, clamped by the tightest cgroup `memory.max`/`memory.current` pair |
| `disk_used_pct`, `inode_used_pct` | worst of the repo, worktree and temp filesystems (deduped by device); `filesystems` has each |
| `pids_used_pct`, `fd_used_pct` | cgroup `pids.current/pids.max`; open fds over the soft `RLIMIT_NOFILE` |

## Ports and adapters

- Port: `ddflow/adapters/host_resources.py` -- `HostResources.read() -> Resources`, with its
  fake `FakeHostResources` in `ddflow/adapters/fakes/` (family page:
  `docs/ddflow/adapters/host_resources.md`).
- Adapter: `ddflow/infra/hostprobe.py` -- `HostProbe`, stdlib only. Linux reads `/proc` and
  `/sys/fs/cgroup`; any other platform takes cpu and memory from the shared host-signals source
  (`ddflow/infra/signals.py`: load, memory), still reads disk and inodes where `statvfs`
  exists, and reports `null` for the rest. Load and
  `meminfo` come from that one source, never a second sampler.
- Each reader is bounded by `HostProbe.timeout_s` (5 s): a stalled mount makes its figure unknown with a "timed out" reason; the rest of the reading survives.
- Every reader is injectable (`proc`, `cgroup`, `paths`, `loadavg`, `ncpu`, `statvfs`, ...), so
  the conformance tests use fixture `/proc` and `/sys/fs/cgroup` trees
  (`tests/test_resources_probe.py`).

The pressure level, its `[resources]` thresholds and what an agent does at each level are in
[docs/ddflow/resources.md](../ddflow/resources.md).
