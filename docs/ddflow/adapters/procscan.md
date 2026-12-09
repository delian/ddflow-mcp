# Adapter family `procscan`

Port: **ProcTable**, declared in `ddflow/adapters/procscan.py` and marked `@port`.

The host's process table as data: `available()`, `own_uid()` and `snapshot()` (every readable
process with its parent, command name, argv and, for this user's own, working directory).
Reads only `stat`, `cmdline`, `status` and the `cwd` link, never a process's own files. Used by
`ddflow lanes` to list user-run agent sessions (HYB-co-visibility, `docs/ddflow/coresident-agents.md`).

- **Default adapter:** `SystemProcTable` (a procfs-shaped directory; `/proc` by default);
  `DEFAULT` is the shared instance. A host with no process table is `available() == False`
  and an empty snapshot, never an error.
- **Fake:** `FakeProcTable` in `ddflow/adapters/fakes/procscan.py`: the processes it is given;
  `available=False` models a host without a table.
- **Conformance cases:** tests/test_adapter_procscan.py.

The pattern is in [README.md](README.md).
