# Adapter family `proccontrol`

Port: **ProcControl**, declared in `ddflow/adapters/proccontrol.py` and marked `@port`.

Inspect one process by its identity and signal it: `boot_id()`, `inspect(pid)` (the live
process's pid, kernel start time, argv, group and parent, or None), `signal(pid, sig, group=)`,
`own_pid()` and `own_pgid()`. It is what the process ledger (`ddflow/services/procs`, see
[the procs guide](../../guide/procs.md)) uses to confirm that a recorded process is still the
same process life before it stops it. It never chooses a target: the ledger does.

- **Default adapter:** `SystemProcControl` (`/proc` and the OS signal call); `DEFAULT` is the
  shared instance. A host without `/proc` answers `inspect` with None, which the ledger reads
  as "cannot confirm", never as "safe to signal".
- **Fake:** `FakeProcControl` in `ddflow/adapters/fakes/proccontrol.py`: the processes it is
  given, every signal recorded, `stubborn` pids that ignore SIGTERM. It can reach no real process.
- **Conformance cases:** tests/test_adapter_proccontrol.py (the real adapter is only pointed at
  processes the test spawned itself).

The pattern is in [README.md](README.md).
