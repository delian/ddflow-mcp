# Adapter family `host_resources`

Port: **HostResources**, declared in `ddflow/adapters/host_resources.py` with its value type
`Resources`: one normalised reading of host capacity (cpu over effective cores, memory, PSI,
disk and inode use, pids, fds). A figure is a percentage or `None` (unknown), never `0`; `reasons`
says why each unknown is unknown. Read by `ddflow resources [--json]` (MCP `ddflow_view
action=resources`); the user-facing page is [docs/guide/resources.md](../../guide/resources.md).

- **Default adapter (stdlib):** `HostProbe` in `ddflow/infra/hostprobe.py` (the home has not moved
  into the family module). Linux reads `/proc` and cgroup v2; another platform takes cpu and
  memory from the shared host-signals source (`ddflow/infra/signals.py`), still reads disk and
  inodes where `statvfs` exists, and leaves the rest unknown.
- **Fake:** `FakeHostResources` in `ddflow/adapters/fakes/host_resources.py`: scripted readings.
- **Conformance cases:** `tests/test_adapter_host_resources.py`; the adapter's fixture
  `/proc` and `/sys/fs/cgroup` tests are in `tests/test_resources_probe.py`.

The pattern is in [README.md](README.md).
